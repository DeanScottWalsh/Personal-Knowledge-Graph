import calendar
import copy
import csv
import json
import queue
import re
import sqlite3
import threading
import unicodedata
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from ontology import (
    NODE_TYPES,
    PROPERTY_TYPES,
    RELATIONSHIP_TYPES,
    NodeType,
    Ontology,
    PropertyDef,
    RelationshipType,
    convert_value,
    load_ontology,
    node_identity,
    range_error,
    choice_error,
    save_ontology,
    value_matches,
)
from storage import load_graph, load_persons, save_graph
from notes_import import collect_note_files, merge_note_files
import account_bridge
import account_import
import generate_topics
import takeout_import

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_FILE = DATA_DIR / "ontology.json"
DATABASE_FILE = DATA_DIR / "graph.db"
SETTINGS_FILE = DATA_DIR / "settings.json"


def load_settings(path):
    """Read the settings JSON file, returning {} when missing or invalid."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(path, updates):
    """Merge keys into the settings JSON file, preserving unrelated settings."""
    data = load_settings(path)
    data.update(updates)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


GENERATION_SCHEDULES = ("daily", "weekly", "monthly")
DEFAULT_GENERATION_SCHEDULE = "monthly"
GENERATION_SCHEDULE_DAYS = {"daily": 1, "weekly": 7}


def normalize_generation_schedule(value):
    text = str(value or "").strip().lower()
    return text if text in GENERATION_SCHEDULES else DEFAULT_GENERATION_SCHEDULE


def add_months(moment, months):
    month_index = moment.month - 1 + months
    year = moment.year + month_index // 12
    month = month_index % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def generation_due_at(schedule, last_run_text):
    """Return when the next scheduled generation is due, or None if no baseline exists."""
    schedule = normalize_generation_schedule(schedule)
    if not last_run_text:
        return None
    try:
        last = datetime.fromisoformat(str(last_run_text))
    except (TypeError, ValueError):
        return None
    if schedule in GENERATION_SCHEDULE_DAYS:
        return last + timedelta(days=GENERATION_SCHEDULE_DAYS[schedule])
    return add_months(last, 1)


def record_generation_feedback(proposal, keys, outcome):
    """Persist generation preview outcomes by evidence profile in settings.json."""
    profile_keys = [key for key in keys if proposal.feedback_profiles.get(key)]
    if not profile_keys:
        return
    settings = load_settings(SETTINGS_FILE)
    feedback = settings.get("generation_feedback")
    if not isinstance(feedback, dict):
        feedback = {}
    for key in profile_keys:
        profile = proposal.feedback_profiles[key]
        entry = feedback.get(profile)
        if not isinstance(entry, dict):
            entry = {"shown": 0, "applied": 0, "removed": 0}
        entry[outcome] = int(entry.get(outcome, 0) or 0) + 1
        feedback[profile] = entry
    try:
        save_settings(SETTINGS_FILE, {"generation_feedback": feedback})
    except OSError:
        pass


def normalize_rejected_suggestions(raw):
    """Return stored rejected suggestions as sorted, deduplicated dict entries."""
    entries = []
    seen_keys = set()
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                key = item.get("key")
                if not isinstance(key, str) or not key.strip():
                    key = generate_topics.suggestion_identity(item.get("kind"), item.get("name"))
                if not key or key in seen_keys:
                    continue
                seen_keys.add(key)
                entries.append({
                    "key": key,
                    "kind": str(item.get("kind") or ""),
                    "name": str(item.get("name") or ""),
                })
            elif isinstance(item, str) and item.strip() and item.strip() not in seen_keys:
                seen_keys.add(item.strip())
                entries.append({"key": item.strip(), "kind": "", "name": ""})
    elif isinstance(raw, dict):
        for key, value in raw.items():
            if value and isinstance(key, str) and key.strip() and key.strip() not in seen_keys:
                seen_keys.add(key.strip())
                entries.append({"key": key.strip(), "kind": "", "name": ""})
    entries.sort(key=lambda item: item["key"])
    return entries


def load_rejected_suggestions(path=None):
    """Read normalized rejected suggestions from settings.json."""
    settings_path = SETTINGS_FILE if path is None else Path(path)
    return normalize_rejected_suggestions(load_settings(settings_path).get("rejected_suggestions"))


def save_rejected_suggestions(entries, path=None):
    """Write normalized rejected suggestions while preserving other settings."""
    settings_path = SETTINGS_FILE if path is None else Path(path)
    save_settings(settings_path, {
        "rejected_suggestions": normalize_rejected_suggestions(entries),
    })


def remove_rejected_suggestions(keys, path=None):
    """Allow the given suggestion keys again. Returns the number removed."""
    wanted = {str(key).strip() for key in keys if str(key).strip()}
    if not wanted:
        return 0
    settings_path = SETTINGS_FILE if path is None else Path(path)
    entries = load_rejected_suggestions(settings_path)
    kept = [entry for entry in entries if entry["key"] not in wanted]
    removed = len(entries) - len(kept)
    if removed:
        save_rejected_suggestions(kept, settings_path)
    return removed


def clear_rejected_suggestions(path=None):
    """Allow every rejected suggestion again. Returns the number removed."""
    settings_path = SETTINGS_FILE if path is None else Path(path)
    entries = load_rejected_suggestions(settings_path)
    if entries:
        save_rejected_suggestions([], settings_path)
    return len(entries)


def record_rejected_suggestion(entry):
    """Persist an explicitly removed Topic/Genre/Related Topic suggestion."""
    identity = generate_topics.suggestion_identity_for_entry(entry)
    if not identity:
        return
    entries = load_rejected_suggestions()
    if any(item["key"] == identity for item in entries):
        return
    entries.append({
        "key": identity,
        "kind": str(entry.get("kind") or ""),
        "name": str(entry.get("name") or ""),
    })
    try:
        save_rejected_suggestions(entries)
    except OSError:
        pass


def account_migration_text(migrated):
    """User-facing note for migrated legacy account-import nodes/links."""
    nodes_migrated = int((migrated or {}).get("nodesMigrated") or 0)
    relationships_migrated = int((migrated or {}).get("relationshipsMigrated") or 0)
    if not nodes_migrated and not relationships_migrated:
        return ""
    return (
        f"Migrated {nodes_migrated} imported product node(s) to Item and "
        f"{relationships_migrated} purchase link(s) to PURCHASED. "
        "Use Save changes to database to keep the migration."
    )


def owner_key(owner):
    """Stable settings key for an owner: 'app' or 'person:<name>'."""
    owner = owner or {}
    if owner.get("type") == "person" and str(owner.get("name") or "").strip():
        return f"person:{str(owner['name']).strip()}"
    return "app"


def owner_label(owner):
    owner = owner or {}
    if owner.get("type") == "person":
        return f"{owner.get('name')} (Person)"
    return "App (default)"


def load_owner_databases(path):
    """Return {owner_key: database_path_str} from the settings file."""
    raw = load_settings(path).get("owner_databases")
    if not isinstance(raw, dict):
        return {}
    return {
        key: value.strip()
        for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, str) and value.strip()
    }


def load_owner(path):
    """Load the owner setting from a JSON settings file.

    Returns {"type": "person", "name": <Person name>} or {"type": "app"} (the default).
    """
    owner = load_settings(path).get("owner")
    if not isinstance(owner, dict):
        return {"type": "app"}
    if owner.get("type") == "person" and str(owner.get("name") or "").strip():
        return {"type": "person", "name": str(owner["name"]).strip()}
    return {"type": "app"}


def save_owner(path, owner):
    """Persist the owner setting to a JSON settings file (keeping other settings)."""
    save_settings(path, {"owner": owner})


def clean_text(text):
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def property_text(prop):
    text = prop.name + ("*" if prop.required else "")
    parts = []
    if prop.type != "str":
        parts.append(prop.type)
    if prop.low is not None or prop.high is not None:
        parts.append(f"({prop.low:g}..{prop.high:g})")
    if prop.unit:
        parts.append(f"[{prop.unit}]")
    if prop.choices:
        parts.append("{" + ", ".join(prop.choices) + "}")
    return text + (":" + "".join(parts) if parts else "")


def format_properties(properties):
    return ", ".join(property_text(p) for p in properties)


def node_line(node_type):
    return f"{node_type.name}: {format_properties(node_type.properties)}"


def rel_line(rel_type):
    return f"{rel_type.source} {rel_type.name} {rel_type.target}"


def rel_definition_line(rel_type):
    line = rel_line(rel_type)
    if rel_type.properties:
        line += f": {format_properties(rel_type.properties)}"
    return line


def to_text(ontology):
    lines = [node_line(nt) for nt in ontology.node_types]
    lines.append("")
    lines.extend(rel_definition_line(rt) for rt in ontology.relationship_types)
    return "\n".join(lines)


def parse_property(part, number):
    text = part.strip()
    required = False
    while text.endswith("*"):
        required = True
        text = text[:-1].rstrip()
    while text.startswith("*"):
        required = True
        text = text[1:].lstrip()
    unit = ""
    if text.endswith("]"):
        start = text.rfind("[")
        if start == -1:
            raise ValueError(f"line {number}: bad property '{part.strip()}' (unit has no opening [)")
        unit = text[start + 1:-1].strip()
        text = text[:start].rstrip()
    range_text = ""
    if text.endswith(")"):
        start = text.rfind("(")
        if start == -1:
            raise ValueError(f"line {number}: bad property '{part.strip()}' (range has no opening ()")
        range_text = text[start + 1:-1]
        text = text[:start].rstrip()
    choices_text = ""
    if text.endswith("}"):
        start = text.rfind("{")
        if start == -1:
            raise ValueError(f"line {number}: bad property '{part.strip()}' (choice list has no opening brace)")
        choices_text = text[start + 1:-1]
        text = text[:start].rstrip()
        if text.endswith(":"):
            text = text[:-1].rstrip()
    name, _, prop_type = text.partition(":")
    name = name.strip()
    prop_type = prop_type.strip()
    while name.endswith("*") or name.startswith("*"):
        required = True
        name = name.strip("*").strip()
    while prop_type.endswith("*") or prop_type.startswith("*"):
        required = True
        prop_type = prop_type.strip("*").strip()
    prop_type = prop_type or "str"
    if not name.isidentifier() or not prop_type.isidentifier():
        raise ValueError(f"line {number}: bad property '{part.strip()}' (write name, name:type or name:type(low..high)[unit])")
    if prop_type not in PROPERTY_TYPES:
        raise ValueError(
            f"line {number}: unknown type '{prop_type}' for '{name}' "
            f"(use one of: {', '.join(PROPERTY_TYPES)})"
        )
    choices = ()
    if choices_text:
        if prop_type != "str":
            raise ValueError(f"line {number}: '{name}' is a {prop_type}, so it cannot have a choice list")
        choices = tuple(c.strip() for c in choices_text.split(",") if c.strip())
        if not choices:
            raise ValueError(f"line {number}: bad choice list '{{{choices_text}}}' for '{name}' (list at least one value)")
    if unit and any(ch.isspace() or ch in "[]:,*()" for ch in unit):
        raise ValueError(f"line {number}: bad unit '[{unit}]' for '{name}' (letters, digits and symbols only)")
    low = high = None
    if range_text:
        if prop_type not in ("int", "float"):
            raise ValueError(f"line {number}: '{name}' is a {prop_type}, so it cannot have a range")
        try:
            low, high = parse_range("(" + range_text + ")")
        except ValueError:
            raise ValueError(f"line {number}: bad range '({range_text})' for '{name}' (write lowest..highest, for example 0..100)") from None
    return PropertyDef(name, prop_type, required, low, high, unit, choices)


def parse_range(text):
    if not text:
        return None, None
    low, high = text[1:-1].split("..")
    return float(low), float(high)




def parse_property_list(text, number):
    parts = []
    current = ""
    depth = 0
    for ch in text:
        if ch == "," and depth == 0:
            parts.append(current)
            current = ""
            continue
        depth += (ch == "{") - (ch == "}")
        current += ch
    parts.append(current)
    return tuple(parse_property(part, number) for part in parts if part.strip())


def from_text(text):
    text = clean_text(text)
    nodes = []
    rels = []
    section = "nodes"
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            section = "rels"
            continue
        if section == "nodes":
            name, _, props = line.partition(":")
            nodes.append(NodeType(name.strip(), parse_property_list(props, number)))
        else:
            definition, _, props_text = line.partition(":")
            parts = definition.split()
            if len(parts) != 3:
                raise ValueError(
                    f"line {number}: expected 'Source RELATIONSHIP Target' "
                    "or 'Source RELATIONSHIP Target: prop, prop*'"
                )
            rels.append(RelationshipType(parts[1], parts[0], parts[2], parse_property_list(props_text, number)))
    return Ontology(tuple(nodes), tuple(rels))


def load_file(path):
    return load_ontology(path)


def save_file(ontology, path):
    save_ontology(ontology, path)


def parse_value(text, prop):
    if prop.type == "list":
        return [part.strip() for part in text.split(",") if part.strip()]
    value = convert_value(text, prop.type, prop.low, prop.high)
    problem = choice_error(value, prop.choices)
    if problem:
        raise ValueError(problem)
    return value


def check_type(owner, prop, value):
    if value is None:
        return
    if not value_matches(value, prop.type):
        raise ValueError(f"{owner}: '{prop.name}' must be a {prop.type}, found '{format_value(value)}'")
    problem = range_error(value, prop.low, prop.high)
    if problem:
        raise ValueError(f"{owner}: '{prop.name}' {problem}, found '{format_value(value)}'")
    problem = choice_error(value, prop.choices)
    if problem:
        raise ValueError(f"{owner}: '{prop.name}' {problem}")


def format_value(value):
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return str(value)


def parse_visit_date(text):
    """Return the YYYY-MM-DD date in a browsing history date cell."""
    text = text.strip()
    if text:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
        for fmt in (
            "%d/%m/%Y %H:%M:%S",
            "%m/%d/%Y %H:%M:%S",
            "%Y/%m/%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
        ):
            try:
                return datetime.strptime(text, fmt).date().isoformat()
            except ValueError:
                pass
        match = re.search(r"\d{4}-\d{2}-\d{2}", text)
        if match:
            return match.group(0)
    raise ValueError(f"unrecognised date '{text}'")


def parse_visit_datetime(text):
    """Return (YYYY-MM-DD, ISO datetime string) from a browsing history DateTime cell."""
    text = text.strip()
    if not text:
        raise ValueError("missing date")
    for parser in (
        lambda t: datetime.fromisoformat(t.replace("Z", "+00:00")),
    ):
        try:
            dt = parser(text)
            return dt.date().isoformat(), dt.isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
    for fmt in (
        "%d/%m/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
    ):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.date().isoformat(), dt.isoformat()
        except ValueError:
            pass
    date_only = parse_visit_date(text)
    return date_only, date_only


def parse_history_csv(path):
    """Return (visits_by_name, occurrences) from an Edge history CSV.

    visits_by_name: {name: (lastVisited date, url, title)} — one entry per unique resource name,
    keeping the most recent visit (and its URL). Name is PageTitle, or URL when PageTitle is blank.
    occurrences: [(dateTime, date, name, url, title)] for every row, newest first by dateTime.
    """
    with open(path, newline="", encoding="utf-8-sig") as file:
        rows = csv.reader(file)
        try:
            header = [cell.strip().lower() for cell in next(rows)]
        except StopIteration:
            raise ValueError("the file is empty") from None
        date_index = next((i for i, name in enumerate(header) if "date" in name or "time" in name), None)
        url_index = next((i for i, name in enumerate(header) if "url" in name), None)
        title_index = next((i for i, name in enumerate(header) if name == "pagetitle"), 2)
        if date_index is None or url_index is None:
            raise ValueError("expected columns DateTime and NavigatedToUrl")
        visits = {}
        occurrences = []
        for number, row in enumerate(rows, start=2):
            url = row[url_index].strip() if url_index < len(row) else ""
            if not url:
                continue
            date_text = row[date_index] if date_index < len(row) else ""
            try:
                date, date_time = parse_visit_datetime(date_text)
            except ValueError as error:
                raise ValueError(f"line {number}: {error}") from None
            title = row[title_index].strip() if title_index < len(row) else ""
            name = title or url
            occurrences.append((date_time, date, name, url, title))
            prev = visits.get(name)
            if prev is None or date_time > prev[0]:
                visits[name] = (date_time, date, url, title)
    if not visits:
        raise ValueError("no rows with a URL were found")
    occurrences.sort(key=lambda item: item[0], reverse=True)
    return {name: (date, url, title) for name, (_dt, date, url, title) in visits.items()}, occurrences


def pick_person_id(nodes):
    for node in nodes:
        if "Person" in node["labels"]:
            return node["id"]
    return None


def merge_history_visits(nodes, relationships, visits_by_name, occurrences, next_id, person_id=None):
    """Merge browser history into Resource nodes and add one INTERACTION relationship per occurrence.

    visits_by_name: {name: (date, url, title)} keeping the most recent visit per resource name.
    occurrences: [(dateTime, date, name, url, title)] for every visit row.
    Returns (new, updated, added_interactions, next_id).
    """
    # Index existing Resource nodes by (name, type) identity and by url for matching legacy rows.
    by_identity = {}
    by_url = {}
    for node in nodes:
        if "Resource" not in node["labels"]:
            continue
        props = node["props"]
        key = (props.get("name"), props.get("type"))
        if key[0] and key[1] and key not in by_identity:
            by_identity[key] = node
        url = props.get("url")
        if url and str(url) not in by_url:
            by_url[str(url)] = node

    new = updated = 0
    name_to_node = {}
    for name, (date, url, title) in visits_by_name.items():
        identity_key = (name, "browserHistory")
        node = by_identity.get(identity_key)
        if node is None:
            # Fallback: match legacy URL-named resource by URL, then rename/retag it.
            node = by_url.get(url)
        if node is None:
            node = {
                "id": f"n{next_id}",
                "labels": ("Resource",),
                "props": {"name": name, "type": "browserHistory", "url": url, "lastVisited": date},
            }
            next_id += 1
            nodes.append(node)
            new += 1
        else:
            props = node["props"]
            changed = False
            if props.get("name") != name:
                props["name"] = name
                changed = True
            if props.get("type") != "browserHistory":
                props["type"] = "browserHistory"
                changed = True
            current = props.get("lastVisited")
            if not current or date > str(current):
                props["lastVisited"] = date
                # URL belongs to the most recent visit for this name.
                if url and props.get("url") != url:
                    props["url"] = url
                changed = True
            elif not props.get("url") and url:
                props["url"] = url
                changed = True
            if changed:
                updated += 1
        by_identity[identity_key] = node
        if url:
            by_url[str(url)] = node
        name_to_node[name] = node

    added_interactions = 0
    if person_id is None:
        person_id = pick_person_id(nodes)
    if person_id is not None and occurrences:
        new_rels = []
        for date_time, date, name, url, title in occurrences:
            node = name_to_node.get(name)
            if node is None:
                # Name may have been blank in a way not represented; should not happen.
                node = by_url.get(url)
            if node is None:
                continue
            new_rels.append({
                "source": person_id,
                "type": "INTERACTION",
                "target": node["id"],
                "props": {"date": date, "dateTime": date_time, "kind": "visit"},
            })
        # Most recent first; occurrences are already sorted newest-first.
        # Replace only browser-visit INTERACTIONs; keep non-visit ones (e.g. kind='modified').
        preserved = [
            r for r in relationships
            if r.get("type") != "INTERACTION"
            or r.get("props", {}).get("kind") not in (None, "", "visit")
        ]
        relationships[:] = new_rels + preserved
        added_interactions = len(new_rels)
    return new, updated, added_interactions, next_id


def parse_firefox_timestamp(value):
    """Convert a Firefox PRTime timestamp (microseconds since epoch) to (date, ISO datetime)."""
    dt = datetime.fromtimestamp(int(value) / 1_000_000)
    return dt.date().isoformat(), dt.isoformat(timespec="seconds")


def parse_firefox_bookmarks(path):
    """Return (bookmarks_by_url, occurrences) from a Firefox JSON bookmarks backup.

    Walks nested bookmark folders (text/x-moz-place-container) and collects bookmark items
    (text/x-moz-place) with a non-empty uri. Timestamps come from dateAdded (falling back to
    lastModified), stored in microseconds.

    bookmarks_by_url: {url: (date, date_time, title, folder)} — one entry per unique URL,
    keeping the most recent bookmark's title and folder path. Name defaults to title, or URL
    when title is blank.
    occurrences: [(dateTime, date, url, title, folder)] for every bookmark entry, newest first.
    """
    with open(path, encoding="utf-8-sig") as file:
        try:
            data = json.load(file)
        except json.JSONDecodeError as error:
            raise ValueError(f"not valid JSON: {error.msg} (line {error.lineno})") from None
    if not isinstance(data, dict) or not isinstance(data.get("children"), list):
        raise ValueError("expected a Firefox bookmarks JSON backup with a root object containing 'children'")

    occurrences = []
    skipped_timestamps = 0

    def walk(node, folder_parts):
        nonlocal skipped_timestamps
        if not isinstance(node, dict):
            return
        node_type = node.get("type")
        uri = str(node.get("uri") or "").strip()
        if node_type != "text/x-moz-place-container" and uri:
            title = str(node.get("title") or "").strip()
            raw_stamp = node.get("dateAdded", node.get("lastModified"))
            if raw_stamp is None:
                raw_stamp = node.get("lastModified")
            try:
                date_str, date_time = parse_firefox_timestamp(raw_stamp)
            except (TypeError, ValueError, OverflowError, OSError):
                skipped_timestamps += 1
                return
            folder = takeout_import.clean_bookmark_folder("/".join(folder_parts))
            occurrences.append((date_time, date_str, uri, title, folder))
            return
        next_parts = folder_parts
        if node_type == "text/x-moz-place-container":
            folder_title = str(node.get("title") or "").strip()
            folder_part = takeout_import.clean_bookmark_folder(folder_title)
            if folder_part:
                next_parts = folder_parts + [folder_part]
        for child in node.get("children") or []:
            walk(child, next_parts)

    walk(data, [])
    if not occurrences:
        detail = " (all bookmark entries had invalid timestamps)" if skipped_timestamps else ""
        raise ValueError(f"no bookmark entries with a URL and valid dateAdded timestamp were found{detail}")

    occurrences.sort(key=lambda item: item[0], reverse=True)
    bookmarks_by_url = {}
    for date_time, date_str, url, title, folder in occurrences:
        if url not in bookmarks_by_url:
            bookmarks_by_url[url] = (date_str, date_time, title, folder)
    return bookmarks_by_url, occurrences


def merge_firefox_bookmarks(
    nodes,
    relationships,
    bookmarks_by_url,
    occurrences,
    next_id,
    person_id=None,
    upload_date=None,
):
    """Merge Firefox bookmarks into type='bookmark' Resource nodes and bookmarked INTERACTIONs.

    One Resource per unique bookmarked URL (matched by url among type='bookmark' Resources),
    with name = bookmark title (or URL when blank, disambiguated if another URL uses that name),
    url, savedDate = upload date (existing non-empty savedDate is kept on re-import), and the
    optional folder = meaningful bookmark folder path.

    When person_id is given, replaces existing INTERACTION edges with kind='bookmarked' with one
    edge per bookmark entry (kind='bookmarked', date, dateTime from dateAdded, newest first).
    Browser-visit and note-modified INTERACTIONs and all other relationships are left untouched.

    Returns (new, updated, unchanged, added_interactions, next_id).
    """
    if upload_date is None:
        upload_date = date.today().isoformat()

    by_url = {}
    other_bookmark_names = set()
    matched_nodes = set()
    for node in nodes:
        if "Resource" in node["labels"] and node["props"].get("type") == "bookmark":
            url = str(node["props"].get("url") or "")
            if url and url not in by_url:
                by_url[url] = node

    # Order by most recent bookmark first for deterministic name assignment.
    ordered_urls = sorted(bookmarks_by_url, key=lambda u: bookmarks_by_url[u][1], reverse=True)

    matched = []
    for url in ordered_urls:
        _date_str, _dt_str, title, folder = bookmarks_by_url[url]
        node = by_url.get(url)
        matched.append((url, title, node, folder))
        if node is not None:
            matched_nodes.add(node["id"])

    for node in nodes:
        if (
            "Resource" in node["labels"]
            and node["props"].get("type") == "bookmark"
            and node["id"] not in matched_nodes
        ):
            name = node["props"].get("name")
            if name:
                other_bookmark_names.add(name)

    new = updated = unchanged = 0
    url_to_node = {}
    assigned_names = set()
    for url, title, node, folder in matched:
        base_name = title or url
        name = base_name
        suffix = 2
        while name in other_bookmark_names or name in assigned_names:
            name = f"{base_name} ({suffix})"
            suffix += 1
        assigned_names.add(name)

        if node is None:
            new_props = {
                "name": name,
                "type": "bookmark",
                "url": url,
                "savedDate": upload_date,
            }
            if folder:
                new_props["folder"] = folder
            node = {
                "id": f"n{next_id}",
                "labels": ("Resource",),
                "props": new_props,
            }
            next_id += 1
            nodes.append(node)
            new += 1
        else:
            props = node["props"]
            existing_saved = props.get("savedDate")
            desired = {
                "name": name,
                "type": "bookmark",
                "url": url,
                "savedDate": str(existing_saved) if existing_saved else upload_date,
            }
            if folder:
                desired["folder"] = folder
            changed = False
            for key, value in desired.items():
                if props.get(key) != value:
                    props[key] = value
                    changed = True
            if changed:
                updated += 1
            else:
                unchanged += 1
        url_to_node[url] = node

    added_interactions = 0
    if person_id is not None:
        new_rels = []
        for date_time, date_str, url, _title, _folder in occurrences:
            node = url_to_node.get(url)
            if node is None:
                continue
            new_rels.append({
                "source": person_id,
                "type": "INTERACTION",
                "target": node["id"],
                "props": {"date": date_str, "dateTime": date_time, "kind": "bookmarked"},
            })
        preserved = [
            r for r in relationships
            if r.get("type") != "INTERACTION" or r.get("props", {}).get("kind") != "bookmarked"
        ]
        relationships[:] = new_rels + preserved
        added_interactions = len(new_rels)

    return new, updated, unchanged, added_interactions, next_id


class EditorTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", padx=8, pady=4)
        ttk.Label(toolbar, text=f"Nodes:  Name: prop, prop*:required, prop:type (types: {', '.join(PROPERTY_TYPES)})   (one per line, before the blank line)").pack(side="left")
        ttk.Label(toolbar, text="Relationships:  Source RELATIONSHIP Target: prop, prop*, prop:type(low..high)[unit]").pack(side="left", padx=16)
        self.text = tk.Text(self, font=("Consolas", 11), undo=True)
        self.text.pack(fill="both", expand=True, padx=8)
        self.text.bind("<KeyRelease>", lambda e: self.status.set("Unapplied changes"))
        bottom = ttk.Frame(self)
        bottom.pack(fill="x", padx=8, pady=4)
        ttk.Button(bottom, text="Apply", command=self.apply).pack(side="left")
        ttk.Button(bottom, text="Save", command=self.save).pack(side="left", padx=4)
        ttk.Button(bottom, text="Reset to defaults", command=self.reset).pack(side="left")
        ttk.Button(bottom, text="Open file", command=self.open_file).pack(side="left", padx=16)
        self.status = tk.StringVar()
        ttk.Label(self, textvariable=self.status, anchor="w").pack(fill="x", padx=8, pady=4)
        if DATA_FILE.exists():
            try:
                self.show(load_file(DATA_FILE))
            except (OSError, ValueError, KeyError, TypeError) as error:
                messagebox.showerror("Ontology editor", f"Could not load {DATA_FILE.name}: {error}")
                self.reset()
        else:
            self.reset()
        self.saved_text = self.editor_text()

    def editor_text(self):
        return self.text.get("1.0", "end-1c")

    def has_unsaved_changes(self):
        return self.editor_text() != self.saved_text

    def show(self, ontology):
        self.text.delete("1.0", "end")
        self.text.insert("1.0", to_text(ontology))
        self.apply()

    def apply(self):
        try:
            ontology = from_text(self.text.get("1.0", "end"))
            ontology.validate()
        except ValueError as error:
            self.status.set(f"Error: {error}")
            return False
        self.app.ontology = ontology
        self.status.set(
            f"OK: {len(ontology.node_types)} node types, "
            f"{len(ontology.relationship_types)} relationships"
        )
        data_tab = getattr(self.app, "data_tab", None)
        if data_tab is not None:
            try:
                data_tab.validate_data()
            except ValueError as error:
                self.status.set(f"Ontology applied, but existing data no longer fits it: {error}")
        settings_tab = getattr(self.app, "settings_tab", None)
        if settings_tab is not None:
            settings_tab.refresh()
        if data_tab is not None and getattr(data_tab, "quick_active", None) is not None:
            data_tab.refresh_quick_suggestions(preserve=False)
        return True

    def save(self):
        if not self.apply():
            return
        save_file(self.app.ontology, DATA_FILE)
        self.saved_text = self.editor_text()
        self.status.set(f"Saved to {DATA_FILE.name}")

    def reset(self):
        self.show(Ontology(NODE_TYPES, RELATIONSHIP_TYPES))

    def open_file(self):
        path = filedialog.askopenfilename(filetypes=[("JSON", "*.json")])
        if not path:
            return
        try:
            self.show(load_file(path))
        except (OSError, ValueError, KeyError, TypeError) as error:
            messagebox.showerror("Ontology editor", f"Not a valid ontology file: {error}")


class SuggestionPanel:
    """Builds 'Suggested relationships to add' rows and collects the ticked relationships.

    Shared by the Add node form and the Data tab quick-add rows. Rows are keyed by
    RelationshipType and expose enabled/endpoint/entries variables.
    """

    def __init__(self, parent, data_tab, title=None, pack_options=None, compact=False):
        self.data_tab = data_tab
        self.compact = compact
        self.pack_options = pack_options if pack_options is not None else {"fill": "x", "padx": 8, "pady": 4}
        self.frame = ttk.LabelFrame(parent, text=title) if title else ttk.Frame(parent)
        self.rows = {}
        self.items = []
        self._show_kwargs = None

    def snapshot(self):
        state = {}
        for rel_type, row in self.rows.items():
            state[rel_type] = {
                "enabled": row["enabled"].get(),
                "endpoint": row["endpoint"].get(),
                "reverse": row["reverse"].get() if row["reversible"] else False,
                "values": {name: variable.get() for name, (variable, prop) in row["entries"].items()},
            }
        return state

    def clear(self):
        for child in self.frame.winfo_children():
            child.destroy()
        self.rows.clear()
        self.items.clear()

    def hide(self):
        self.clear()
        self.frame.pack_forget()

    def _rebuild(self):
        kwargs = self._show_kwargs
        if kwargs is None:
            return
        self.show(
            kwargs["labels"],
            preserve=True,
            prop_defaults=kwargs["prop_defaults"],
            footer=kwargs["footer"],
        )

    def show(self, labels, *, preserve=True, prefer_owner=False, prop_defaults=None, footer=None):
        """(Re)build suggestion rows for a new node with the given labels.

        preserve keeps ticked/enabled state, endpoints, reverse direction and property
        values from the previous rows when the same relationship is still suggested.
        prefer_owner resets Person endpoints to the owner Person even if another Person
        was chosen. prop_defaults(prop) optionally fills blank relationship properties.
        footer(frame) adds widgets below the rows (for example an Add button).
        """
        dt = self.data_tab
        self._show_kwargs = {"labels": list(labels), "prop_defaults": prop_defaults, "footer": footer}
        state = self.snapshot() if preserve else {}
        self.clear()
        labels = self._show_kwargs["labels"]
        suggestions = [
            rt for rt in dt.ontology().relationship_types
            if rt.source in labels or rt.target in labels
        ]
        for rel_type in suggestions:
            saved = state.get(rel_type, {})
            source_selected = rel_type.source in labels
            target_selected = rel_type.target in labels
            # When both ends match the new node's labels (e.g. Topic -> Topic), the default
            # keeps the existing node as the source and offers a Reverse order checkbox.
            reversible = source_selected and target_selected
            reverse_value = bool(saved.get("reverse", False)) if reversible else False
            new_is_source = reverse_value if reversible else source_selected
            other_type = rel_type.target if new_is_source else rel_type.source
            matching = [dt.node_title(node) for node in dt.nodes if other_type in node["labels"]]
            if other_type == "Person":
                owner_title = dt.owner_person_title()
                if owner_title in matching:
                    matching = [owner_title] + [m for m in matching if m != owner_title]
            if new_is_source:
                text = f"New {rel_type.source} -[{rel_type.name}]-> {rel_type.target}"
            else:
                text = f"{rel_type.source} -[{rel_type.name}]-> New {rel_type.target}"

            endpoint_value = saved.get("endpoint", "")
            if prefer_owner and other_type == "Person":
                endpoint_value = ""
            if not endpoint_value and other_type == "Person":
                endpoint_value = dt.owner_person_title()
            if endpoint_value not in matching:
                endpoint_value = ""
            endpoint = tk.StringVar(value=endpoint_value)

            values = dict(saved.get("values", {}))
            if prop_defaults is not None:
                for prop in rel_type.properties:
                    if not values.get(prop.name):
                        values[prop.name] = prop_defaults(prop)

            item = ttk.Frame(self.frame)
            if self.compact:
                item.pack(fill="x", padx=4, pady=2)
                item.columnconfigure(1, weight=1)
            else:
                item.pack(fill="x", padx=6, pady=2)
            enabled = tk.BooleanVar(value=saved.get("enabled", False))
            text_var = tk.StringVar(value=text)
            ttk.Checkbutton(item, textvariable=text_var, variable=enabled).grid(row=0, column=0, columnspan=2, sticky="w")
            reverse = tk.BooleanVar(value=reverse_value)
            next_row = 1
            if reversible:
                ttk.Checkbutton(
                    item, text="Reverse order", variable=reverse, command=self._rebuild
                ).grid(row=1, column=0, columnspan=2, sticky="w", padx=(20, 0))
                next_row = 2

            entries = {}
            if self.compact:
                ttk.Label(item, text=f"Other {other_type} node").grid(row=next_row, column=0, sticky="w", padx=(16, 6))
                ttk.Combobox(
                    item, state="readonly" if matching else "disabled", values=matching,
                    textvariable=endpoint, width=34,
                ).grid(row=next_row, column=1, sticky="w")
                if rel_type.properties:
                    props_frame = ttk.Frame(item)
                    props_frame.grid(row=next_row + 1, column=0, columnspan=2, sticky="w", padx=(16, 0), pady=(2, 0))
                    entries = dt.make_property_entries(props_frame, rel_type.properties, values, compact=True)
            else:
                ttk.Label(item, text=f"Other {other_type} node").grid(row=next_row, column=0, sticky="w", padx=(20, 4))
                ttk.Combobox(
                    item, state="readonly" if matching else "disabled", values=matching,
                    textvariable=endpoint, width=36,
                ).grid(row=next_row, column=1, sticky="w")
                if rel_type.properties:
                    props_frame = ttk.Frame(item)
                    props_frame.grid(row=next_row + 1, column=1, sticky="w")
                    entries = dt.make_property_entries(props_frame, rel_type.properties, values)

            row = {
                "rt": rel_type,
                "new_is_source": new_is_source,
                "other_type": other_type,
                "reversible": reversible,
                "reverse": reverse,
                "text_var": text_var,
                "enabled": enabled,
                "endpoint": endpoint,
                "entries": entries,
            }
            self.rows[rel_type] = row
            self.items.append(row)

        if self.items:
            if footer is not None:
                footer(self.frame)
            self.frame.pack(**self.pack_options)
        else:
            self.frame.pack_forget()
        return len(self.items)

    def collect(self):
        dt = self.data_tab
        found = []
        for rel_type, row in self.rows.items():
            if not row["enabled"].get():
                continue
            other_type = row["other_type"]
            other_id = dt.selected_node_id(row["endpoint"])
            other_node = dt.node_by_id(other_id) if other_id else None
            if other_node is None or other_type not in other_node["labels"]:
                raise ValueError(
                    f"{rel_line(rel_type)}: select an existing {other_type} node or untick it"
                )
            props = {}
            for name, (variable, prop) in row["entries"].items():
                value = variable.get().strip()
                if not value:
                    if prop.required:
                        raise ValueError(f"{rel_line(rel_type)}: '{name}' is required")
                    continue
                try:
                    props[name] = parse_value(value, prop)
                except ValueError as error:
                    raise ValueError(f"{rel_line(rel_type)}: '{name}': {error}") from None
            found.append((rel_type, "source" if row["new_is_source"] else "target", other_id, props))
        return found


class TakeoutPreviewDialog(tk.Toplevel):
    """Phase 0 dry-run preview for a Google Takeout ZIP archive."""

    def __init__(self, app, data_tab, archive_path):
        super().__init__(data_tab)
        self.app = app
        self.data_tab = data_tab
        self.title("Google Takeout preview (dry run)")
        self.geometry("900x640")
        self.minsize(760, 520)
        try:
            self.transient(app.winfo_toplevel())
        except tk.TclError:
            pass
        self.archive_path = str(archive_path)
        self.last_report = None
        self.last_text = ""
        self.last_import = None
        self._preview_signature = None
        self.category_vars = {}
        self.option_vars = {}

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)

        file_row = ttk.Frame(outer)
        file_row.pack(fill="x", pady=(0, 6))
        ttk.Label(file_row, text="Takeout ZIP archive:").pack(side="left")
        self.path_var = tk.StringVar(value=self.archive_path)
        self.path_entry = ttk.Entry(file_row, textvariable=self.path_var, width=70)
        self.path_entry.pack(side="left", fill="x", expand=True, padx=6)
        self.path_entry.bind("<Return>", lambda event: self.run_preview())
        self.browse_button = ttk.Button(file_row, text="Browse...", command=self.browse_archive)
        self.browse_button.pack(side="left")

        cats_box = ttk.LabelFrame(outer, text="Categories to preview", padding=6)
        cats_box.pack(fill="x", pady=(0, 6))
        for index, (key, label, phase) in enumerate(takeout_import.CATEGORY_SPECS):
            var = tk.BooleanVar(value=key in takeout_import.DEFAULT_CATEGORIES)
            self.category_vars[key] = var
            checkbutton = ttk.Checkbutton(cats_box, text=f"Phase {phase} - {label}", variable=var)
            checkbutton.grid(row=index % 5, column=index // 5, sticky="w", padx=(0, 12), pady=1)

        opts_box = ttk.LabelFrame(outer, text="Limits for aggregated categories", padding=6)
        opts_box.pack(fill="x", pady=(0, 6))
        for index, key in enumerate(takeout_import.DEFAULT_OPTIONS):
            option_frame = ttk.Frame(opts_box)
            option_frame.grid(
                row=index // 3, column=index % 3, sticky="w",
                padx=(0 if index % 3 == 0 else 12, 0), pady=1,
            )
            ttk.Label(option_frame, text=takeout_import.OPTION_LABELS[key] + ":").pack(side="left", padx=(0, 2))
            var = tk.StringVar(value=str(takeout_import.DEFAULT_OPTIONS[key]))
            self.option_vars[key] = var
            ttk.Entry(option_frame, textvariable=var, width=6).pack(side="left")

        action_row = ttk.Frame(outer)
        action_row.pack(fill="x", pady=(0, 6))
        self.preview_button = ttk.Button(action_row, text="Preview selected (dry run)", command=self.run_preview)
        self.preview_button.pack(side="left")
        self.import_button = ttk.Button(
            action_row, text="Import selected", command=self.import_selected, state="disabled"
        )
        self.import_button.pack(side="left", padx=(6, 0))
        ttk.Label(
            action_row,
            text="Preview is read-only; Import adds selected Phase 1/2/3/4 categories to the Data tab only.",
            foreground="#555555",
        ).pack(side="left", padx=10)
        self.close_button = ttk.Button(action_row, text="Close", command=self.close)
        self.close_button.pack(side="right")

        report_frame = ttk.Frame(outer)
        report_frame.pack(fill="both", expand=True)
        self.report_text = tk.Text(report_frame, wrap="word", height=20, state="disabled")
        scrollbar = ttk.Scrollbar(report_frame, orient="vertical", command=self.report_text.yview)
        self.report_text.configure(yscrollcommand=scrollbar.set)
        self.report_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.protocol("WM_DELETE_WINDOW", self.close)
        self.set_report("Select categories and click 'Preview selected (dry run)' - no data is saved.")
        self.run_preview()

    def set_report(self, text):
        self.report_text.configure(state="normal")
        self.report_text.delete("1.0", "end")
        self.report_text.insert("1.0", text)
        self.report_text.configure(state="disabled")

    def selected_categories(self):
        return [key for key, _label, _phase in takeout_import.CATEGORY_SPECS if self.category_vars[key].get()]

    def read_options(self):
        return takeout_import.normalize_options({key: variable.get() for key, variable in self.option_vars.items()})

    def browse_archive(self):
        path = filedialog.askopenfilename(
            parent=self,
            title="Select Google Takeout ZIP archive",
            filetypes=[("ZIP archive", "*.zip"), ("All files", "*.*")],
        )
        if path:
            self.path_var.set(path)
            self.run_preview()

    def current_signature(self):
        return (
            self.path_var.get().strip(),
            tuple(self.selected_categories()),
            tuple((key, self.option_vars[key].get().strip()) for key in sorted(self.option_vars)),
        )

    def run_preview(self):
        """Parse the archive and show a dry-run report. Never writes data."""
        path = self.path_var.get().strip()
        self.archive_path = path
        categories = self.selected_categories()
        self.import_button.configure(state="disabled")
        if not categories:
            self.last_report = None
            self._preview_signature = None
            self.last_text = "Select at least one category to preview."
            self.set_report(self.last_text)
            return
        try:
            options = self.read_options()
            report = takeout_import.preview_archive(
                path,
                categories=categories,
                options=options,
                existing_nodes=self.data_tab.nodes,
                existing_ontology=self.data_tab.ontology(),
            )
        except Exception as error:
            self.last_report = None
            self._preview_signature = None
            self.last_text = f"Preview failed:\n{error}"
            self.set_report(self.last_text)
            self.data_tab.status.set(f"Takeout preview failed: {error}")
            return
        self.last_report = report
        self._preview_signature = self.current_signature()
        self.last_text = takeout_import.format_preview(report)
        self.set_report(self.last_text)
        if any(key in takeout_import.IMPORTABLE_CATEGORIES for key in categories):
            self.import_button.configure(state="normal")
        self.data_tab.status.set(
            f"Takeout dry-run preview: {report['totals']['nodes']} candidate nodes, "
            f"{report['totals']['relationships']} relationships, {report['totals']['duplicates']} duplicates skipped "
            "(nothing saved)."
        )

    def format_import_result(self, result):
        phases = {
            takeout_import.CATEGORY_PHASES.get(key)
            for key in result.get("categories", {})
            if takeout_import.CATEGORY_PHASES.get(key)
        }
        if len(phases) == 1:
            phase_title = f"PHASE {next(iter(phases))}"
        elif phases:
            phase_title = "PHASES " + "-".join(str(phase) for phase in sorted(phases))
        else:
            phase_title = "IMPORT"
        lines = [
            f"GOOGLE TAKEOUT {phase_title} IMPORT COMPLETE",
            "",
            result["status"],
            "",
            f"New nodes: {result['nodes_created']}; new relationships: {result['relationships_created']}; "
            f"duplicates skipped: {result['duplicates_skipped']}",
        ]
        for key, stats in result.get("categories", {}).items():
            lines.append(f"- {takeout_import.CATEGORY_LABELS.get(key, key)}: {stats}")
        if result.get("ontology_updated"):
            lines.append("Ontology: approved additions needed by the import were added and saved to the ontology file.")
        if result.get("negatives_saved"):
            lines.append(f"Saved {result['negatives_saved']} negative preference(s) to settings.")
        if result.get("skipped_categories"):
            lines.append(
                "Skipped later-phase categories: "
                + ", ".join(takeout_import.CATEGORY_LABELS.get(k, k) for k in result["skipped_categories"])
            )
        for warning in result.get("warnings", []):
            lines.append(f"Warning: {warning}")
        lines.append("")
        lines.append("The imported items are in the Data tab (not saved to the database yet). Use Save changes to database to keep them.")
        return "\n".join(lines)

    def import_selected(self):
        """Run the import for selected Phase 1/2/3/4 categories after confirmation."""
        categories = self.selected_categories()
        importable = [key for key in categories if key in takeout_import.IMPORTABLE_CATEGORIES]
        if not importable:
            messagebox.showinfo(
                "Import Google Takeout",
                "Import is available for Phase 1, Phase 2, Phase 3 and Phase 4 categories: NotebookLM, Keep notes, "
                "Saved lists/Discover likes, Play Books, YouTube, Google News, Search queries, Chrome bookmarks/history "
                "and Maps places. Select at least one of these categories.",
                parent=self,
            )
            return
        if self.last_report is None or self._preview_signature != self.current_signature():
            self.run_preview()
        if self.last_report is None:
            return
        skipped = [key for key in categories if key not in importable]
        selected_results = [r for r in self.last_report["categories"] if r["key"] in importable]
        node_total = sum(sum(r["nodes"].values()) for r in selected_results)
        rel_total = sum(sum(r["relationships"].values()) for r in selected_results)
        dup_total = sum(r["duplicates"] for r in selected_results)
        lines = [
            f"Import Google Takeout data from {Path(self.path_var.get().strip()).name} into the Data tab?",
            "",
        ]
        for key in importable:
            result = next((r for r in selected_results if r["key"] == key), None)
            if result is not None:
                lines.append(
                    f"- {result['label']}: {sum(result['nodes'].values())} candidate nodes, "
                    f"{sum(result['relationships'].values())} relationships"
                )
        lines.append("")
        lines.append(
            f"Estimated new: {node_total} nodes, {rel_total} relationships; {dup_total} duplicates skipped."
        )
        phase1_selected = [key for key in importable if key in takeout_import.DEFAULT_CATEGORIES]
        phase2_selected = [key for key in importable if takeout_import.CATEGORY_PHASES.get(key) == 2]
        phase3_selected = [key for key in importable if takeout_import.CATEGORY_PHASES.get(key) == 3]
        phase4_selected = [key for key in importable if takeout_import.CATEGORY_PHASES.get(key) == 4]
        if phase1_selected:
            lines.append(
                "Approved ontology changes if not already present: Resource.type choices 'book'/'chat' "
                "and Question.promptType."
            )
        if "youtube" in phase2_selected:
            lines.append(
                "Approved ontology changes if not already present: Resource.type choice 'channel', "
                "Person -[FOLLOWS]-> Resource, and INTERACTION kind choices 'watched'/'liked'."
            )
        if "search" in phase3_selected:
            lines.append(
                "Approved ontology changes if not already present: Resource.type choice 'searchQuery'."
            )
        if "maps" in phase4_selected:
            lines.append(
                "Approved ontology changes if not already present: Place label, Person -[VISITED]-> Place "
                "and Person -[SAVED]-> Place."
            )
        if skipped:
            lines.append(
                "Later-phase categories are preview-only for now and will be skipped: "
                + ", ".join(takeout_import.CATEGORY_LABELS[key] for key in skipped)
            )
        lines.append("Data is added to the Data tab; click Save changes to database to keep it.")
        if not messagebox.askyesno("Import Google Takeout", "\n".join(lines), parent=self):
            self.data_tab.status.set("Takeout import cancelled.")
            return
        try:
            result = self.data_tab.import_takeout_archive(
                self.path_var.get().strip(), categories=importable, options=self.read_options()
            )
        except Exception as error:
            self.last_import = None
            self.last_text = f"Import failed:\n{error}"
            self.set_report(self.last_text)
            self.data_tab.status.set(f"Takeout import failed: {error}")
            self.import_button.configure(state="disabled")
            return
        self.last_import = result
        self.last_text = self.format_import_result(result)
        self.set_report(self.last_text)
        self.import_button.configure(state="disabled")

    def close(self):
        if getattr(self.data_tab, "takeout_dialog", None) is self:
            self.data_tab.takeout_dialog = None
        self.destroy()


class GenerationPreviewDialog(tk.Toplevel):
    """Preview of generated topics, genres, links and keyword updates; Apply edits the Data tab only."""

    def __init__(self, data_tab, proposal):
        super().__init__(data_tab)
        self.data_tab = data_tab
        self.proposal = proposal
        self.title("Generate topics and genres (preview)")
        self.geometry("900x640")
        self.minsize(760, 520)
        try:
            self.transient(data_tab.winfo_toplevel())
        except tk.TclError:
            pass

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)
        ttk.Label(
            outer,
            text=(
                "Preview only. Remove any topic or genre suggestion you do not want, then Apply adds the rest "
                "to the Data tab. Nothing is saved to the database until you click Save changes to database."
            ),
            wraplength=860,
            justify="left",
        ).pack(anchor="w", pady=(0, 6))

        suggestions_box = ttk.LabelFrame(outer, text="Topic / genre suggestions", padding=6)
        suggestions_box.pack(fill="x", pady=(0, 6))
        list_row = ttk.Frame(suggestions_box)
        list_row.pack(fill="x")
        self.suggestion_list = tk.Listbox(list_row, height=6, exportselection=False, activestyle="dotbox")
        list_scroll = ttk.Scrollbar(list_row, orient="vertical", command=self.suggestion_list.yview)
        self.suggestion_list.configure(yscrollcommand=list_scroll.set)
        self.suggestion_list.pack(side="left", fill="x", expand=True)
        list_scroll.pack(side="right", fill="y")
        self.suggestion_list.bind("<Delete>", lambda event: self.remove_selected())
        self.suggestion_list.bind("<BackSpace>", lambda event: self.remove_selected())
        suggestion_actions = ttk.Frame(suggestions_box)
        suggestion_actions.pack(fill="x", pady=(4, 0))
        self.remove_button = ttk.Button(
            suggestion_actions, text="Remove selected suggestion", command=self.remove_selected
        )
        self.remove_button.pack(side="left")
        self.suggestion_count = tk.StringVar(value="")
        ttk.Label(
            suggestion_actions, textvariable=self.suggestion_count, foreground="#555555"
        ).pack(side="left", padx=(8, 0))

        action_row = ttk.Frame(outer)
        action_row.pack(fill="x", pady=(0, 6))
        self.apply_button = ttk.Button(action_row, text="Apply to Data tab", command=self.apply)
        self.apply_button.pack(side="left")
        ttk.Button(action_row, text="Close", command=self.close).pack(side="right")

        report_frame = ttk.Frame(outer)
        report_frame.pack(fill="both", expand=True)
        self.report_text = tk.Text(report_frame, wrap="word", height=14, state="disabled")
        scrollbar = ttk.Scrollbar(report_frame, orient="vertical", command=self.report_text.yview)
        self.report_text.configure(yscrollcommand=scrollbar.set)
        self.report_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh_view()
        self._record_feedback(
            [entry["key"] for entry in proposal.suggestions
             if entry["key"] != generate_topics.CLEANUP_KEY],
            "shown",
        )

    def _record_feedback(self, keys, outcome):
        """Persist preview shown/applied/removed counts by evidence profile."""
        record_generation_feedback(self.proposal, keys, outcome)

    def set_report(self, text):
        self.report_text.configure(state="normal")
        self.report_text.delete("1.0", "end")
        self.report_text.insert("1.0", text)
        self.report_text.configure(state="disabled")

    def refresh_view(self):
        """Redraw the suggestion list, report and button states from self.proposal."""
        self.suggestion_list.configure(state="normal")
        self.suggestion_list.delete(0, "end")
        for entry in self.proposal.suggestions:
            label = entry.get("label")
            if not label:
                prefix = "New" if entry.get("new") else "Existing"
                label = f"{prefix} {entry['kind']}: {entry['name']}"
                links = entry.get("links", 0)
                if links:
                    label += f"  ({links} link{'s' if links != 1 else ''})"
            self.suggestion_list.insert("end", label)
        if self.proposal.suggestions:
            self.suggestion_count.set(
                f"{len(self.proposal.suggestions)} suggestion(s). Removed suggestions are left out of Apply."
            )
            self.remove_button.configure(state="normal")
        else:
            self.suggestion_list.configure(state="disabled")
            self.suggestion_count.set("No topic or genre suggestions left.")
            self.remove_button.configure(state="disabled")
        self.apply_button.configure(state="disabled" if self.proposal.is_empty() else "normal")
        self.set_report(self.proposal.report)

    def remove_selected(self):
        selection = self.suggestion_list.curselection()
        if not selection or selection[0] >= len(self.proposal.suggestions):
            return
        entry = self.proposal.suggestions[selection[0]]
        if not generate_topics.remove_suggestion(self.proposal, entry["key"]):
            return
        record_rejected_suggestion(entry)
        self._record_feedback([entry["key"]], "removed")
        self.refresh_view()
        if self.proposal.suggestions:
            index = min(selection[0], len(self.proposal.suggestions) - 1)
            self.suggestion_list.selection_set(index)
            self.suggestion_list.activate(index)
            self.suggestion_list.see(index)

    def close(self):
        self.destroy()

    def apply(self):
        data_tab = self.data_tab
        if self.proposal.is_empty():
            return
        new_nodes = len(self.proposal.new_nodes)
        new_rels = sum(1 for rel in self.proposal.relationships if rel.get("status") != "update")
        updated_rels = sum(1 for rel in self.proposal.relationships if rel.get("status") == "update")
        updates = len(self.proposal.updates)
        deleted_pages = len(self.proposal.deletions)
        node_ids_before, rel_ids_before = data_tab.visible_snapshot()
        data_tab.next_id = generate_topics.apply_proposal(
            data_tab.nodes, data_tab.relationships, data_tab.next_id, self.proposal
        )
        self._record_feedback(
            [entry["key"] for entry in self.proposal.suggestions
             if entry["key"] != generate_topics.CLEANUP_KEY],
            "applied",
        )
        data_tab.mark_new_items_visible(node_ids_before, rel_ids_before)
        data_tab.refresh_tree()
        data_tab.generation_status.set("")
        data_tab.status.set(
            f"Applied generation preview: {new_nodes} new node(s), {new_rels} new link(s), "
            f"{updated_rels} updated generated link(s), {updates} keyword update(s), "
            f"{deleted_pages} history page(s) deleted. "
            "Use Save changes to database to keep them."
        )
        self.destroy()


ACCOUNT_KIND_LABELS = {
    "video": "Video",
    "movie": "Film",
    "series": "Series",
    "episode": "Episode",
    "product": "Product",
    "productList": "Product list",
}


def _account_preview_text(value, limit=90):
    text = str("" if value is None else value).replace("\r", " ").replace("\n", " ").strip()
    if len(text) > limit:
        return text[:limit - 1] + "…"
    return text


def _account_props_diff(before, after, limit=4):
    parts = []
    for name in sorted(set(before) | set(after)):
        if before.get(name) == after.get(name):
            continue
        old = _account_preview_text(before.get(name), 70) or "—"
        new = _account_preview_text(after.get(name), 70) or "—"
        parts.append(f"{name}: {old} → {new}")
    if len(parts) > limit:
        parts = parts[:limit] + [f"… {len(parts) - limit} more changed field(s)"]
    return "; ".join(parts)


def account_batch_label(batch):
    """Short one-line label for a pending account-import batch selector."""
    flow_parts = []
    for flow in batch.get("flows", []):
        label = account_import.FLOW_LABELS.get(flow.get("flow"), flow.get("flow") or "Flow")
        flow_parts.append(f"{label} ({flow.get('status', 'unknown')})")
    collected = str(batch.get("collectedAt") or "").replace("T", " ")[:16]
    profile = str((batch.get("context") or {}).get("profile") or "").strip()
    parts = []
    if collected:
        parts.append(collected)
    parts.append("; ".join(flow_parts) or "Collected data")
    if profile:
        parts.append(f'profile "{profile}"')
    return " — ".join(parts)


def account_coverage_text(batch):
    """Human-readable coverage report for a validated account-import batch."""
    lines = []
    profile = str((batch.get("context") or {}).get("profile") or "").strip()
    header = f"Collected {str(batch.get('collectedAt') or 'at an unknown time').replace('T', ' ')}"
    if profile:
        header += f' for profile "{profile}"'
    header += f" (source: {batch.get('source', 'unknown')})."
    lines.append(header)
    for flow in batch.get("flows", []):
        label = account_import.FLOW_LABELS.get(flow.get("flow"), flow.get("flow") or "Flow")
        line = f"{label}: {flow.get('status', 'unknown')}"
        date_range = flow.get("dateRange")
        if date_range:
            line += f" · {date_range.get('first')} to {date_range.get('last')}"
        lines.append(line)
        if flow.get("stopReason"):
            lines.append(f"  Stopped: {flow['stopReason']}")
        lines.append(
            f"  Records in batch: {len(flow.get('resources') or [])} resources, "
            f"{len(flow.get('interactions') or [])} interactions, "
            f"{len(flow.get('memberships') or [])} list memberships."
        )
        for warning in flow.get("warnings") or []:
            lines.append(f"  Warning: {warning}")
    return "\n".join(lines)


def account_plan_preview(plan, nodes, limit=200):
    """Return (sample_rows, total_change_count) for the review dialog."""
    names = {}
    for node in nodes:
        if "Resource" not in node.get("labels", ()):
            continue
        props = node.get("props") or {}
        key = props.get("sourceId")
        if isinstance(key, str) and key:
            names[key] = props.get("name") or key
    for change in plan["nodes"]["add"]:
        names[change["key"]] = change["props"].get("name") or change["key"]
    for change in plan["nodes"]["update"]:
        names[change["key"]] = change["after"].get("name") or names.get(change["key"], change["key"])
    nodes_by_id = {node.get("id"): node for node in nodes}
    for change in plan["nodes"]["unchanged"]:
        if change["key"] in names:
            continue
        node = nodes_by_id.get(change.get("id")) or {}
        props = node.get("props") or {}
        names[change["key"]] = props.get("name") or change["key"]

    def name_of(key):
        return names.get(key, key or "—")

    rows = []
    total = 0

    def add(action, kind, item, details):
        nonlocal total
        total += 1
        if len(rows) < limit:
            rows.append((action, kind, _account_preview_text(item, 120), _account_preview_text(details, 380)))

    for change in plan["nodes"]["add"]:
        props = change["props"]
        labels = change.get("labels") or ()
        details = change["key"]
        if "Item" in labels:
            kind = "Item"
            if props.get("type"):
                details += f" · Type: {props['type']}"
            if props.get("categories"):
                details += " · Categories: " + ", ".join(
                    str(category) for category in props["categories"]
                )
        else:
            kind = ACCOUNT_KIND_LABELS.get(props.get("type"), "Resource")
            if props.get("genres"):
                details += " · Genres: " + ", ".join(str(genre) for genre in props["genres"])
        if props.get("url"):
            details += f" · {props['url']}"
        add("New", kind, props.get("name") or change["key"], details)
    for change in plan["nodes"]["update"]:
        props = change["after"]
        labels = change.get("labels") or ()
        kind = "Item" if "Item" in labels else ACCOUNT_KIND_LABELS.get(props.get("type"), "Resource")
        add("Update", kind, props.get("name") or change["key"], _account_props_diff(change["before"], change["after"]))

    def relationship_row(action, change):
        rel_type = change["type"]
        before = change.get("before") or {}
        after = change.get("after") or change.get("props") or {}
        if rel_type == "INTERACTION":
            kind = str(after.get("kind") or before.get("kind") or "interaction").capitalize()
            item = name_of(change.get("target_key"))
            if action == "New":
                details = ", ".join(
                    f"{name}={_account_preview_text(after.get(name), 60)}"
                    for name in ("count", "first", "last", "date", "rating")
                    if name in after
                )
            else:
                details = _account_props_diff(before, after)
            return kind, item, details
        if rel_type == "PURCHASED":
            item = name_of(change.get("target_key"))
            if action == "New":
                details = ", ".join(
                    f"{name}={_account_preview_text(after.get(name), 60)}"
                    for name in ("count", "first", "last")
                    if name in after
                )
            else:
                details = _account_props_diff(before, after)
            return "Purchased", item, details
        if rel_type == "CONTAINS":
            item = name_of(change.get("target_key"))
            if action == "New":
                details = f"List: {name_of(change.get('source_key'))}"
                extras = ", ".join(
                    f"{name}={_account_preview_text(after.get(name), 60)}"
                    for name in ("dateAdded", "quantity") if name in after
                )
                if extras:
                    details += f" · {extras}"
            else:
                details = _account_props_diff(before, after)
            return "List membership", item, details
        if rel_type == "PART_OF":
            action_item = name_of(change.get("source_key"))
            if action == "New":
                return "Part of", action_item, f"Series: {name_of(change.get('target_key'))}"
            return "Part of", action_item, _account_props_diff(before, after)
        return rel_type, name_of(change.get("target_key")), _account_props_diff(before, after)

    for change in plan["relationships"]["add"]:
        kind, item, details = relationship_row("New", change)
        add("New", kind, item, details)
    for change in plan["relationships"]["update"]:
        kind, item, details = relationship_row("Update", change)
        add("Update", kind, item, details)
    return rows, total


class AccountImportReviewDialog(tk.Toplevel):
    """Review and apply batches received from the browser extension."""

    def __init__(self, app, data_tab):
        super().__init__(app)
        self.app = app
        self.data_tab = data_tab
        self.title("Review collected account data")
        self.geometry("980x740")
        self.minsize(780, 580)
        self.transient(app)
        self.protocol("WM_DELETE_WINDOW", self.close)

        self.batches = []
        self.current_batch = None
        self.current_plan = None
        self.persons = []
        self.ontology_updated = False
        self.batch_index = 0

        self.batch_var = tk.StringVar(value="")
        self.person_var = tk.StringVar(value="")
        self.remove_var = tk.BooleanVar(value=False)
        self.summary_var = tk.StringVar(value="")
        self.note_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(
            value="Review the coverage and preview. Nothing is added to the Data tab until you click Apply."
        )

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)

        batch_row = ttk.Frame(outer)
        batch_row.pack(fill="x", pady=(0, 4))
        ttk.Label(batch_row, text="Waiting batch:").pack(side="left")
        self.batch_combo = ttk.Combobox(
            batch_row, textvariable=self.batch_var, state="readonly", width=95,
        )
        self.batch_combo.pack(side="left", fill="x", expand=True, padx=(8, 0))
        self.batch_combo.bind("<<ComboboxSelected>>", self.on_batch_selected)

        coverage_box = ttk.LabelFrame(outer, text="Coverage", padding=6)
        coverage_box.pack(fill="x", pady=(4, 4))
        self.coverage_text = tk.Text(
            coverage_box, height=7, wrap="word", relief="flat", borderwidth=0,
            background="#f7f8fa", padx=8, pady=6, font=("Segoe UI", 9),
        )
        self.coverage_text.pack(fill="x")

        person_box = ttk.LabelFrame(outer, text="Attach interactions to", padding=6)
        person_box.pack(fill="x", pady=4)
        ttk.Label(person_box, text="Person:").pack(side="left")
        self.person_combo = ttk.Combobox(
            person_box, textvariable=self.person_var, state="readonly", width=44,
        )
        self.person_combo.pack(side="left", padx=(8, 8))
        self.person_combo.bind("<<ComboboxSelected>>", self.on_person_selected)
        self.person_hint = ttk.Label(person_box, text="", foreground="#555555")
        self.person_hint.pack(side="left", fill="x", expand=True)

        preview_box = ttk.LabelFrame(
            outer, text="Preview — nothing is changed until you click Apply to Data tab", padding=6,
        )
        preview_box.pack(fill="both", expand=True, pady=4)
        ttk.Label(
            preview_box, textvariable=self.summary_var, wraplength=930, justify="left",
        ).pack(anchor="w")
        tree_frame = ttk.Frame(preview_box)
        tree_frame.pack(fill="both", expand=True, pady=(6, 4))
        self.preview_tree = ttk.Treeview(
            tree_frame, columns=("action", "kind", "item", "details"),
            show="headings", height=13,
        )
        for column, title, width in (
            ("action", "Action", 70), ("kind", "Kind", 120),
            ("item", "Item", 240), ("details", "Details", 470),
        ):
            self.preview_tree.heading(column, text=title)
            self.preview_tree.column(column, width=width, anchor="w")
        self.preview_tree.pack(side="left", fill="both", expand=True)
        preview_scroll = ttk.Scrollbar(
            tree_frame, orient="vertical", command=self.preview_tree.yview,
        )
        preview_scroll.pack(side="right", fill="y")
        self.preview_tree.configure(yscrollcommand=preview_scroll.set)
        self.preview_tree.tag_configure("new", foreground="#166534")
        self.preview_tree.tag_configure("update", foreground="#92400e")
        ttk.Label(
            preview_box, textvariable=self.note_var, wraplength=930, justify="left",
            foreground="#555555",
        ).pack(anchor="w")

        self.remove_check = ttk.Checkbutton(
            outer, variable=self.remove_var, command=self.update_preview,
            text="Also remove products no longer present in the imported list(s)",
        )

        actions = ttk.Frame(outer)
        actions.pack(fill="x", pady=(6, 0))
        self.apply_button = ttk.Button(
            actions, text="Apply to Data tab", command=self.apply_selected,
        )
        self.apply_button.pack(side="left")
        ttk.Button(actions, text="Close", command=self.close).pack(side="left", padx=(8, 0))
        ttk.Label(
            outer, textvariable=self.status_var, anchor="w", wraplength=930, justify="left",
        ).pack(fill="x", pady=(8, 0))

        self.ontology_updated = self.data_tab.ensure_account_import_ontology()
        self.refresh_batch_list()

    # ------------------------------------------------------------------

    def close(self):
        self.destroy()

    def _set_coverage_text(self, text):
        self.coverage_text.configure(state="normal")
        self.coverage_text.delete("1.0", "end")
        self.coverage_text.insert("1.0", text)
        self.coverage_text.configure(state="disabled")

    def refresh_batch_list(self, select_batch_id=None):
        bridge = getattr(self.app, "account_bridge", None)
        self.batches = bridge.pending_batches() if bridge is not None else []
        if not self.batches:
            self.current_batch = None
            self.current_plan = None
            labels = ["No collected batches are waiting."]
            self.batch_combo.configure(values=labels, state="disabled")
            self.batch_var.set(labels[0])
            self._set_coverage_text(
                "No collected batches are waiting. Start the browser extension runner, or use "
                "Settings → Import batch file... to load a saved batch."
            )
            self.preview_tree.delete(*self.preview_tree.get_children())
            self.summary_var.set("No collected batches are waiting.")
            self.note_var.set("")
            self.person_combo.configure(values=[], state="disabled")
            self.person_var.set("")
            self.person_hint.configure(text="")
            self.remove_check.pack_forget()
            self.remove_var.set(False)
            self.apply_button.configure(state="disabled")
            return

        labels = [account_batch_label(entry["batch"]) for entry in self.batches]
        self.batch_combo.configure(values=labels, state="readonly")
        index = 0
        if select_batch_id is not None:
            for position, entry in enumerate(self.batches):
                if entry["batch"]["batchId"] == select_batch_id:
                    index = position
                    break
        self.batch_index = index
        self.batch_combo.current(index)
        self.refresh_current_batch()

    def on_batch_selected(self, event=None):
        index = self.batch_combo.current()
        if not 0 <= index < len(self.batches):
            return
        self.batch_index = index
        self.remove_var.set(False)
        self.refresh_current_batch()

    def refresh_current_batch(self):
        if not self.batches:
            return
        self.current_batch = self.batches[self.batch_index]["batch"]
        self.remove_var.set(False)
        self._set_coverage_text(account_coverage_text(self.current_batch))
        self.refresh_person_choices()
        self.update_preview()

    def refresh_person_choices(self):
        self.persons = [
            node for node in self.data_tab.nodes if "Person" in node.get("labels", ())
        ]
        values = [self.data_tab.node_title(node) for node in self.persons]
        self.person_combo.configure(values=values, state="readonly" if values else "disabled")
        if not values:
            self.person_combo.set("")
            return
        default_index = 0
        owner = getattr(self.app, "owner", None) or {}
        if owner.get("type") == "person":
            for index, node in enumerate(self.persons):
                if node.get("props", {}).get("name") == owner.get("name"):
                    default_index = index
                    break
        self.person_combo.current(default_index)
        self.person_var.set(values[default_index])

    def selected_person_id(self):
        index = self.person_combo.current()
        if 0 <= index < len(self.persons):
            return self.persons[index]["id"]
        return None

    @staticmethod
    def batch_needs_person(batch):
        return any(flow.get("interactions") for flow in batch.get("flows", []))

    def on_person_selected(self, event=None):
        self.update_preview()

    def update_preview(self):
        batch = self.current_batch
        if batch is None:
            return
        needs_person = self.batch_needs_person(batch)
        person_id = self.selected_person_id()
        if needs_person and person_id is None:
            self.current_plan = None
            self.preview_tree.delete(*self.preview_tree.get_children())
            self.summary_var.set(
                "This batch contains interactions, but there is no Person in the Data tab to attach them to."
            )
            self.note_var.set(
                "Add the person these records belong to in the Data tab, then open this review again."
            )
            self.person_hint.configure(text="No Person nodes are in the Data tab.")
            self.remove_check.pack_forget()
            self.apply_button.configure(state="disabled")
            return

        try:
            plan = account_import.plan_import(
                self.data_tab.nodes, self.data_tab.relationships, batch, person_id=person_id,
            )
        except ValueError as error:
            self.current_plan = None
            self.preview_tree.delete(*self.preview_tree.get_children())
            self.summary_var.set(f"Cannot preview this batch: {error}")
            self.note_var.set("Nothing was changed.")
            self.remove_check.pack_forget()
            self.apply_button.configure(state="disabled")
            return

        self.current_plan = plan
        summary = plan["summary"]
        parts = [
            f"Resources: {summary['nodesAdded']} new, {summary['nodesUpdated']} updated, "
            f"{summary['nodesUnchanged']} unchanged.",
            f"Relationships: {summary['relationshipsAdded']} new, "
            f"{summary['relationshipsUpdated']} updated, {summary['relationshipsUnchanged']} unchanged.",
        ]
        if needs_person and person_id is not None:
            parts.append(f"Interactions will belong to {self.person_var.get()}.")
        if plan.get("warnings"):
            parts.append("Plan warnings: " + " ".join(plan["warnings"]))
        self.summary_var.set(" ".join(parts))
        self.person_hint.configure(
            text="Interactions use this Person." if needs_person else "No interactions in this batch."
        )

        rows, total = account_plan_preview(plan, self.data_tab.nodes, limit=200)
        self.preview_tree.delete(*self.preview_tree.get_children())
        for action, kind, item, details in rows:
            self.preview_tree.insert(
                "", "end", values=(action, kind, item, details),
                tags=("new" if action == "New" else "update",),
            )
        absent = summary["absentMemberships"]
        if absent:
            self.remove_check.configure(
                text=(
                    f"Also remove {absent} imported product membership(s) no longer present "
                    "in a complete list snapshot"
                )
            )
            self.remove_check.pack(anchor="w", before=self.apply_button.master)
        else:
            self.remove_check.pack_forget()

        notes = []
        if total == 0:
            notes.append("This batch has no new or updated records.")
        elif total > len(rows):
            notes.append(f"Showing the first {len(rows)} of {total} new/updated records.")
        else:
            notes.append(f"{total} new/updated record(s) will be applied.")
        if absent:
            notes.append(
                f"{absent} item(s) are no longer in a complete list snapshot; they are kept unless "
                "you tick the removal option."
            )
        notes.append("Use Save changes to database in the Data tab to keep the changes.")
        self.note_var.set(" ".join(notes))

        has_changes = (
            summary["nodesAdded"] + summary["nodesUpdated"]
            + summary["relationshipsAdded"] + summary["relationshipsUpdated"]
        ) > 0 or (self.remove_var.get() and absent > 0)
        self.apply_button.configure(state="normal" if has_changes else "disabled")

    def apply_selected(self):
        batch = self.current_batch
        if batch is None:
            return
        needs_person = self.batch_needs_person(batch)
        person_id = self.selected_person_id()
        if needs_person and person_id is None:
            self.update_preview()
            return
        try:
            plan = account_import.plan_import(
                self.data_tab.nodes, self.data_tab.relationships, batch, person_id=person_id,
            )
        except ValueError as error:
            messagebox.showerror("Apply account import", str(error), parent=self)
            return
        summary = plan["summary"]
        remove_absent = bool(self.remove_var.get() and summary["absentMemberships"] > 0)
        has_changes = (
            summary["nodesAdded"] + summary["nodesUpdated"]
            + summary["relationshipsAdded"] + summary["relationshipsUpdated"]
        ) > 0 or (remove_absent and summary["absentMemberships"] > 0)
        if not has_changes:
            self.status_var.set("Nothing to apply: every record in this batch is already in the Data tab.")
            self.update_preview()
            return

        batch_id = batch["batchId"]
        remaining_ids = [
            entry["batch"]["batchId"] for entry in self.batches
            if entry["batch"]["batchId"] != batch_id
        ]
        node_ids_before, rel_ids_before = self.data_tab.visible_snapshot()
        try:
            result = account_import.apply_plan(
                self.data_tab.nodes, self.data_tab.relationships, self.data_tab.next_id,
                plan, remove_absent_memberships=remove_absent,
            )
        except ValueError as error:
            messagebox.showerror("Apply account import", str(error), parent=self)
            return

        self.data_tab.next_id = result["nextId"]
        self.data_tab.mark_new_items_visible(node_ids_before, rel_ids_before)
        if self.data_tab.editing is not None or self.data_tab.entries:
            self.data_tab.cancel_editing()
        elif self.ontology_updated:
            self.data_tab.build_form()
        self.data_tab.refresh_tree()
        if getattr(self.data_tab, "quick_active", None) is not None:
            self.data_tab.refresh_quick_suggestions(preserve=False)
        self.data_tab.mark_generation_data_changed()

        bridge = getattr(self.app, "account_bridge", None)
        if bridge is not None:
            bridge.remove_pending(batch_id)
        self.data_tab.refresh_account_import_label()
        settings_tab = getattr(self.app, "settings_tab", None)
        if settings_tab is not None:
            settings_tab.refresh_bridge_status()

        message = (
            f"Added account data to the Data tab: {result['nodesAdded']} new resource(s), "
            f"{result['nodesUpdated']} updated resource(s), {result['relationshipsAdded']} new "
            f"relationship(s), {result['relationshipsUpdated']} updated relationship(s), "
            f"{result['membershipsRemoved']} membership(s) removed. "
            "Use Save changes to database to keep them."
        )
        self.data_tab.status.set(message)
        next_batch_id = None
        if remaining_ids:
            next_batch_id = remaining_ids[min(self.batch_index, len(remaining_ids) - 1)]
        self.refresh_batch_list(select_batch_id=next_batch_id)
        self.status_var.set(message)


class DataTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.nodes = []
        self.relationships = []
        self.next_id = 1
        self.selected_labels = []
        self.rel_index = None
        self.prop_values = {}
        self.rel_prop_values = {}
        self.entries = {}
        self.entries_owner = None
        self._press_selection = ()
        self.editing = None
        self.kind = tk.StringVar(value="node")
        self.rel_choice = tk.StringVar()
        self.from_choice = tk.StringVar()
        self.to_choice = tk.StringVar()
        self.status = tk.StringVar()
        self.saved_data = ([], [])
        self._load_migration_note = ""
        # Lazy view: only non-Resource nodes are listed at first; clicking a node reveals
        # its relationships and the nodes on the other end. Load full database shows all.
        self.lazy_view = False
        self.expanded_node_ids = set()
        self.shown_node_ids = set()
        self.extra_shown_relationships = []
        self._extra_shown_rel_ids = set()
        self._suspend_tree_select = False
        self._generation_queue = None
        self.generation_running = False
        self.generation_status = tk.StringVar(value="")

        self.canvas = tk.Canvas(self, highlightthickness=0)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.vsb.pack(side="right", fill="y")
        self.content = ttk.Frame(self.canvas)
        self.content_window = self.canvas.create_window((0, 0), window=self.content, anchor="nw")
        self.content.bind("<Configure>", lambda event: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(self.content_window, width=event.width))
        self.canvas.bind_all("<MouseWheel>", self.on_page_wheel)

        self.recommended_heading = ttk.Label(
            self.content, text="Recommended Actions", anchor="center", font=("Segoe UI", 12, "bold")
        )
        self.recommended_heading.pack(fill="x", padx=8, pady=(8, 2))
        self.recommended_body = ttk.Frame(self.content)
        self.recommended_body.pack(fill="x", padx=8, pady=(0, 2))
        self.recommended_body.pack_propagate(False)
        self.recommended_body.configure(height=140)
        self.import_frame = ttk.LabelFrame(self.recommended_body, text="Import")
        self.account_import_label = tk.StringVar(
            value="Review data collected by the browser extension"
        )
        import_rows = (
            ("Download bookmarks from Firefox and select file", self.import_bookmarks),
            ("Download browsing history from Edge and select file", self.import_browsing_history),
            ("Import notes, pdfs, text files and word documents", self.open_notes_import),
            ("Import Google Takeout and preview useful data", self.open_takeout_import),
        )
        for label_text, command in import_rows:
            row = ttk.Frame(self.import_frame)
            row.pack(fill="x", padx=6, pady=2)
            ttk.Label(row, text=label_text).pack(side="left")
            ttk.Button(row, text="Import", command=command).pack(side="left", padx=(8, 0))
        account_row = ttk.Frame(self.import_frame)
        account_row.pack(fill="x", padx=6, pady=2)
        ttk.Label(account_row, textvariable=self.account_import_label).pack(side="left")
        ttk.Button(account_row, text="Review", command=self.open_account_import_review).pack(
            side="left", padx=(8, 0)
        )
        self.refresh_account_import_label()

        self.quick_frame = ttk.LabelFrame(self.recommended_body, text="Add about you (quick add)")
        self.quick_rows = []
        self.quick_active = None
        quick_specs = (
            ("add a topic or genre you are interested in", "Topic", ("Topic", "Genre")),
            ("add an activity you do", "Activity", ("Activity",)),
            ("add a goal you have", "Goal", ("Goal",)),
            ("add a project you are working on", "Project", ("Project",)),
            ("add someone you know, follow or admire", "Person", ("Person",)),
            ("add a question you'd like answered", "Question", ("Question",)),
            ("add a random thought or idea", "Idea", ("Idea",)),
        )
        for index, (label_text, label, label_options) in enumerate(quick_specs):
            container = ttk.Frame(self.quick_frame)
            container.pack(fill="x", padx=4, pady=2)
            row_frame = ttk.Frame(container)
            row_frame.pack(fill="x")
            row_frame.columnconfigure(1, weight=1)
            label_widget = ttk.Label(row_frame, text=label_text)
            label_widget.grid(row=0, column=0, sticky="w", padx=(0, 6))
            var = tk.StringVar()
            entry = ttk.Entry(row_frame, textvariable=var, width=12)
            entry.grid(row=0, column=1, sticky="ew", padx=(0, 6))
            button = ttk.Button(row_frame, text="Add", width=5, command=lambda i=index: self.quick_add_node(i))
            button.grid(row=0, column=2, sticky="e")
            entry.bind("<FocusIn>", lambda event, i=index: self.show_quick_suggestions(i))
            entry.bind("<Button-1>", lambda event, i=index: self.show_quick_suggestions(i))
            entry.bind("<Return>", lambda event, i=index: self.quick_add_node(i))
            label_widget.bind("<Button-1>", lambda event, e=entry: e.focus_set())
            # Inline suggestion area directly below this row's question; packed only when active.
            slot = ttk.Frame(container)
            header = ttk.Frame(slot)
            header.pack(fill="x")
            panel = SuggestionPanel(slot, self, pack_options={"fill": "x"}, compact=True)
            self.quick_rows.append({
                "label_text": label_text,
                "label_var": tk.StringVar(value=label),
                "label_options": label_options,
                "var": var,
                "container": container,
                "frame": row_frame,
                "label_widget": label_widget,
                "entry": entry,
                "button": button,
                "slot": slot,
                "header": header,
                "panel": panel,
            })

        # Import and quick-add are placed side by side inside recommended_body; its
        # height follows the taller panel (see update_top_panels_height).
        self._top_panels_geom = None
        self._top_panels_height = 140
        self.recommended_body.bind("<Configure>", self.layout_top_panels, add="+")
        self.quick_frame.bind("<Configure>", lambda event: self.update_top_panels_height(), add="+")
        self.import_frame.bind("<Configure>", lambda event: self.update_top_panels_height(), add="+")

        self.manual_heading = ttk.Label(
            self.content, text="Manual Data Input & Edit", anchor="center", font=("Segoe UI", 12, "bold")
        )
        self.manual_heading.pack(fill="x", padx=8, pady=(8, 2))
        self.top_row = ttk.Frame(self.content)
        self.top_row.pack(fill="x", padx=8, pady=(4, 4))
        ttk.Label(self.top_row, text="Add:").pack(side="left")
        for text, value in (("Node", "node"), ("Relationship", "relationship")):
            ttk.Radiobutton(self.top_row, text=text, value=value, variable=self.kind, command=self.on_kind_change).pack(side="left", padx=8)

        self.mode = tk.StringVar()
        ttk.Label(self.content, textvariable=self.mode, anchor="w", font=("Segoe UI", 10, "bold")).pack(fill="x", padx=8, pady=2)
        self.form = ttk.Frame(self.content)
        self.form.pack(fill="x", padx=8, pady=4)
        self.suggestions_slot = ttk.Frame(self.content)
        self.suggestions_slot.pack(fill="x")
        self.suggestion_panel = SuggestionPanel(
            self.suggestions_slot,
            self,
            title="Suggested relationships to add with this node",
        )
        self.suggestions_frame = self.suggestion_panel.frame
        self.suggestion_rows = self.suggestion_panel.rows
        self.viewer_heading = ttk.Label(
            self.content, text="Data Viewer", anchor="center", font=("Segoe UI", 12, "bold")
        )
        self.viewer_heading.pack(fill="x", padx=8, pady=(10, 2))
        self.filter_label = None
        self.filter_labels = ["All"]
        self.filter_var = tk.StringVar(value="All")
        self.filter = ttk.Frame(self.content)
        self.filter_canvas = tk.Canvas(self.filter, height=30, highlightthickness=0)
        self.filter_inner = ttk.Frame(self.filter_canvas)
        self.filter_window = self.filter_canvas.create_window((0, 0), window=self.filter_inner, anchor="nw")
        self.filter_scroll = ttk.Scrollbar(self.filter, orient="horizontal", command=self.filter_canvas.xview)
        self.filter_canvas.configure(xscrollcommand=self.filter_scroll.set)
        self.filter_inner.bind("<Configure>", lambda event: self.filter_canvas.configure(scrollregion=self.filter_canvas.bbox("all")))
        self.filter_canvas.bind("<MouseWheel>", self.on_filter_wheel)
        self.filter_canvas.pack(fill="x")
        self.filter_scroll.pack(fill="x")
        self.filter.pack(fill="x", padx=8)
        self.data_label = ttk.Label(self.content, text="Data (click a row to load it into the form for editing):")
        self.data_label.pack(anchor="w", padx=8)
        self.build_form()

        table_frame = ttk.Frame(self.content)
        table_frame.pack(fill="x", padx=8)
        self.tree = ttk.Treeview(table_frame, columns=("kind", "text"), show="headings", height=12)
        self.tree.heading("kind", text="Kind")
        self.tree.heading("text", text="Item")
        self.tree.column("kind", width=110)
        self.tree.column("text", width=640)
        self.tree.pack(side="left", fill="x", expand=True)
        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        scrollbar.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<<TreeviewSelect>>", self.on_item_select)
        self.tree.bind("<ButtonPress-1>", self.on_tree_press)
        self.tree.bind("<ButtonRelease-1>", self.on_tree_click)
        generate_row = ttk.Frame(self.content)
        generate_row.pack(fill="x", padx=8, pady=(4, 0))
        self.generate_button = ttk.Button(
            generate_row, text="Generate topics and genres", command=self.start_generation
        )
        self.generate_button.pack(side="left")
        ttk.Label(
            generate_row,
            textvariable=self.generation_status,
            foreground="#555555",
        ).pack(side="left", padx=(8, 0))
        buttons = ttk.Frame(self.content)
        buttons.pack(fill="x", padx=8, pady=4)
        ttk.Button(buttons, text="Delete selected", command=self.delete_selected).pack(side="left")
        ttk.Button(buttons, text="Load full database", command=self.load_from_database).pack(side="left", padx=(8, 8))
        ttk.Button(buttons, text="Save changes to database", command=self.save_to_database).pack(side="left")
        if hasattr(self.app, "active_db_var"):
            ttk.Label(buttons, textvariable=self.app.active_db_var, wraplength=520, justify="right").pack(side="right", padx=(12, 0))
        ttk.Label(self.content, textvariable=self.status, anchor="w").pack(fill="x", padx=8, pady=4)
        self.layout_top_panels()

    def layout_top_panels(self, event=None):
        """Place Import and quick-add panels side by side inside the Recommended Actions body."""
        if not hasattr(self, "quick_frame"):
            return
        total = self.recommended_body.winfo_width()
        if total <= 1:
            total = self.content.winfo_width()
        if total <= 1:
            total = 979
        left_x, right_margin, gap, top_y = 0, 0, 8, 0
        import_req = self.import_frame.winfo_reqwidth() or 478
        avail = max(200, total - left_x - right_margin - gap)
        if avail < import_req + 240:
            import_w = max(180, int(avail * 0.5))
        else:
            import_w = import_req
        quick_x = left_x + import_w + gap
        quick_w = max(140, total - right_margin - quick_x)
        geom = (left_x, top_y, import_w, quick_x, quick_w)
        if geom != self._top_panels_geom:
            self._top_panels_geom = geom
            self.import_frame.place(x=left_x, y=top_y, width=import_w)
            self.quick_frame.place(x=quick_x, y=top_y, width=quick_w)
        self.update_top_panels_height()

    def update_top_panels_height(self):
        if not hasattr(self, "recommended_body"):
            return
        try:
            self.import_frame.update_idletasks()
            self.quick_frame.update_idletasks()
            height = max(self.import_frame.winfo_reqheight(), self.quick_frame.winfo_reqheight()) + 4
        except tk.TclError:
            return
        if height > 20 and height != self._top_panels_height:
            self._top_panels_height = height
            self.recommended_body.configure(height=height)

    def on_page_wheel(self, event):
        name = str(event.widget)
        if not (name == str(self.canvas) or name.startswith(str(self.content) + ".")):
            return
        if event.widget is self.tree:
            return
        self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def ontology(self):
        return self.app.ontology

    def database_file(self):
        """Active database path (follows owner database switches)."""
        path = getattr(self.app, "database_path", None)
        return Path(path) if path is not None else Path(DATABASE_FILE)

    def owner_person_node(self):
        """Return the owner Person node from self.nodes, or None if owner is app or not loaded."""
        owner = getattr(self.app, "owner", None) or {}
        if owner.get("type") != "person":
            return None
        name = owner.get("name")
        if not name:
            return None
        for node in self.nodes:
            if "Person" in node["labels"] and node["props"].get("name") == name:
                return node
        return None

    def owner_person_title(self):
        node = self.owner_person_node()
        return self.node_title(node) if node is not None else ""

    def automatic_person_id(self):
        """Person id for automatically created relationships: owner Person if set and present, else first Person."""
        node = self.owner_person_node()
        if node is not None:
            return node["id"]
        return pick_person_id(self.nodes)

    @property
    def quick_suggestion_items(self):
        """Suggestion rows of the currently open quick-add row."""
        if self.quick_active is None:
            return []
        return self.quick_rows[self.quick_active]["panel"].items

    def show_quick_suggestions(self, index):
        row = self.quick_rows[index]
        if index == self.quick_active and row["slot"].winfo_ismapped():
            return
        if self.quick_active is not None and self.quick_active != index:
            old = self.quick_rows[self.quick_active]
            old["panel"].hide()
            old["slot"].pack_forget()
        self.quick_active = index
        row["slot"].pack(fill="x", padx=(20, 2), pady=(2, 4))
        self.refresh_quick_suggestions(preserve=False)

    def hide_quick_suggestions(self):
        if self.quick_active is not None:
            row = self.quick_rows[self.quick_active]
            row["panel"].hide()
            row["slot"].pack_forget()
        self.quick_active = None
        self.update_top_panels_height()

    def refresh_quick_suggestions(self, preserve=True, prefer_owner=False):
        if self.quick_active is None:
            return
        row = self.quick_rows[self.quick_active]
        label = row["label_var"].get()
        header = row["header"]
        for child in header.winfo_children():
            child.destroy()

        top = ttk.Frame(header)
        top.pack(fill="x")
        ttk.Label(top, text=f"Suggested relationships to add with this {label}").pack(side="left")
        ttk.Button(top, text="Hide", width=5, command=self.hide_quick_suggestions).pack(side="right")

        if len(row["label_options"]) > 1:
            type_row = ttk.Frame(header)
            type_row.pack(fill="x", pady=2)
            ttk.Label(type_row, text="Node type:").pack(side="left", padx=(0, 6))
            combo = ttk.Combobox(
                type_row, textvariable=row["label_var"], values=list(row["label_options"]),
                state="readonly", width=10,
            )
            combo.pack(side="left")
            combo.bind("<<ComboboxSelected>>", lambda event: self.refresh_quick_suggestions(preserve=False))

        ttk.Label(
            header,
            text="Use Add above for a simple node, or tick relationships and click 'Add node with relationships' below.",
            wraplength=430,
            justify="left",
        ).pack(anchor="w", pady=(0, 2))

        index = self.quick_active
        row["add_with_relationships_button"] = None

        def add_footer(frame, index=index):
            button = ttk.Button(
                frame,
                text="Add node with relationships",
                command=lambda: self.quick_add_node(index, with_relationships=True),
            )
            button.pack(anchor="w", padx=4, pady=(4, 2))
            row["add_with_relationships_button"] = button

        count = row["panel"].show(
            [label],
            preserve=preserve,
            prefer_owner=prefer_owner,
            prop_defaults=self.default_quick_rel_prop,
            footer=add_footer,
        )
        if count == 0:
            ttk.Label(
                header,
                text=f"No relationships involving {label} are in the current ontology.",
                wraplength=430,
                justify="left",
            ).pack(anchor="w", pady=2)
        self.update_top_panels_height()

    @staticmethod
    def default_quick_rel_prop(prop):
        if prop.choices:
            for preferred in ("friend", "sometimes"):
                if preferred in prop.choices:
                    return preferred
            return prop.choices[0]
        if prop.required and prop.type in ("int", "float"):
            return "1"
        return ""

    def collect_quick_suggestions(self):
        if self.quick_active is None:
            return []
        return self.quick_rows[self.quick_active]["panel"].collect()

    def quick_add_node(self, index, with_relationships=False):
        """Add a node from a quick-add row.

        The row's Add button adds a simple node. with_relationships=True (the
        'Add node with relationships' button under the suggestions) also creates any
        ticked suggested relationships.
        """
        row = self.quick_rows[index]
        text = row["var"].get().strip()
        if not text:
            self.status.set("Type a value in the quick-add input first")
            row["entry"].focus_set()
            return
        label = row["label_var"].get()
        ontology = self.ontology()
        try:
            node_type = ontology.node_type(label)
        except KeyError:
            self.status.set(f"Node not added: '{label}' is not in the current ontology")
            return
        required = node_type.required_properties()
        if required:
            primary_prop = required[0]
        else:
            named = [p for p in node_type.properties if p.name == "name"]
            primary_prop = named[0] if named else (node_type.properties[0] if node_type.properties else None)
        try:
            props = {}
            if primary_prop is not None:
                props[primary_prop.name] = parse_value(text, primary_prop)
            for prop in required:
                if prop.name not in props or props[prop.name] in (None, ""):
                    raise ValueError(f"'{prop.name}' is required (use the full form below to fill it)")
            suggested = (
                self.collect_quick_suggestions()
                if with_relationships and index == self.quick_active
                else []
            )
            candidate = {"id": None, "labels": (label,), "props": props}
            identity = node_identity(candidate, ontology)
            if identity is not None:
                for other in self.nodes:
                    if node_identity(other, ontology) == identity:
                        _, names, values = identity
                        shown = ", ".join(f"{n}='{format_value(v)}'" for n, v in zip(names, values))
                        raise ValueError(f"{label} with {shown} already exists ({self.node_title(other)})")
        except ValueError as error:
            self.status.set(f"Node not added: {error}")
            return

        node_ids_before, rel_ids_before = self.visible_snapshot()
        identifier = f"n{self.next_id}"
        self.next_id += 1
        self.nodes.append({"id": identifier, "labels": (label,), "props": props})
        for rt, side, other_id, rel_props in suggested:
            if side == "source":
                self.relationships.append({"source": identifier, "type": rt.name, "target": other_id, "props": rel_props})
            else:
                self.relationships.append({"source": other_id, "type": rt.name, "target": identifier, "props": rel_props})
        self.mark_new_items_visible(node_ids_before, rel_ids_before)
        ticked = index == self.quick_active and any(
            item["enabled"].get() for item in self.quick_suggestion_items
        )
        row["var"].set("")
        self.refresh_tree()
        self.refresh_suggestions()
        if index == self.quick_active:
            self.refresh_quick_suggestions(preserve=True)
        if suggested:
            self.status.set(f"Added {identifier} ({label}: {text}) with {len(suggested)} relationship(s)")
        elif ticked and not with_relationships:
            self.status.set(
                f"Added {identifier} ({label}: {text}) without relationships. "
                "Click 'Add node with relationships' to include the ticked suggestions."
            )
        else:
            self.status.set(f"Added {identifier} ({label}: {text})")

    def has_unsaved_changes(self):
        if (self.nodes, self.relationships) != self.saved_data:
            return True
        if not self.entries:
            return False
        item = self.editing[1] if self.is_editing(self.entries_owner) else None
        for name, (variable, prop) in self.entries.items():
            text = variable.get().strip()
            if item is None:
                if text:
                    return True
            elif text != (format_value(item["props"][name]) if name in item["props"] else ""):
                return True
        return False

    def is_editing(self, kind):
        return self.editing is not None and self.editing[0] == kind

    def clear_form(self):
        for child in self.form.winfo_children():
            child.destroy()

    def build_form(self):
        if self.kind.get() == "node" and self.entries_owner == "node":
            self.remember_property_values()
        if self.kind.get() == "relationship" and self.entries_owner == "relationship":
            for name, (variable, prop) in self.entries.items():
                if variable.get():
                    self.rel_prop_values[name] = variable.get()
        self.clear_form()
        ontology = self.ontology()
        if self.kind.get() == "node":
            self.build_node_form(ontology)
        else:
            self.build_relationship_form(ontology)
        self.update_filter_tabs()
        self.update_mode()

    def update_mode(self):
        if self.is_editing("node"):
            self.mode.set(f"Editing node {self.node_title(self.editing[1])}. Save changes replaces this node.")
        elif self.is_editing("relationship"):
            self.mode.set(f"Editing relationship {self.describe_relationship(self.editing[1])}. Save changes replaces it.")
        elif self.kind.get() == "node":
            self.mode.set("Adding a new node. It is created only when you click Add node.")
        else:
            self.mode.set("Adding a new relationship. It is created only when you click Add relationship.")

    def on_kind_change(self):
        if self.editing is not None:
            self.cancel_editing()
        else:
            self.build_form()

    def cancel_editing(self):
        self.editing = None
        self.entries = {}
        self.prop_values = {}
        self.rel_prop_values = {}
        self.from_choice.set("")
        self.to_choice.set("")
        self.rel_index = None
        self.build_form()

    def build_node_form(self, ontology):
        labels = [nt.name for nt in ontology.node_types]
        self.form.columnconfigure(1, weight=1)
        left = ttk.Frame(self.form)
        left.grid(row=0, column=0, sticky="nw")
        ttk.Label(left, text="Labels (select one or more)").pack(anchor="w")
        self.label_list = tk.Listbox(left, selectmode="extended", height=min(len(labels), 10), exportselection=False)
        selected_indices = []
        for index, label in enumerate(labels):
            self.label_list.insert("end", label)
            if label in self.selected_labels:
                self.label_list.selection_set(index)
                selected_indices.append(index)
        if selected_indices:
            self.label_list.see(selected_indices[0])
        self.label_list.pack(anchor="w", pady=(2, 0))
        self.label_list.bind("<<ListboxSelect>>", self.on_labels_change)
        self.props_frame = ttk.Frame(self.form)
        self.props_frame.grid(row=0, column=1, sticky="nw", padx=16)
        self.build_property_entries(self.props_frame, self.node_properties(ontology), self.prop_values, "node")
        if self.is_editing("node"):
            buttons = ttk.Frame(self.form)
            buttons.grid(row=1, column=0, columnspan=2, sticky="w", pady=4)
            ttk.Button(buttons, text="Save changes", command=self.save_node).pack(side="left")
            ttk.Button(buttons, text="Cancel", command=self.cancel_editing).pack(side="left", padx=4)
        else:
            ttk.Button(self.form, text="Add node", command=self.add_node).grid(row=1, column=0, columnspan=2, sticky="w", pady=4)
        self.refresh_suggestions()

    def node_properties(self, ontology):
        found = []
        for label in self.selected_labels:
            try:
                node_type = ontology.node_type(label)
            except KeyError:
                continue
            for prop in node_type.properties:
                if prop.name not in [p.name for p in found]:
                    found.append(prop)
        found.sort(key=lambda p: not p.required)
        return found

    def on_labels_change(self, event=None):
        self.remember_property_values()
        self.selected_labels = [self.label_list.get(i) for i in self.label_list.curselection()]
        self.build_property_entries(self.props_frame, self.node_properties(self.ontology()), self.prop_values, "node")
        self.refresh_suggestions()

    def build_property_entries(self, frame, properties, values, owner="node"):
        self.entries_owner = owner
        for child in frame.winfo_children():
            child.destroy()
        self.entries = self.make_property_entries(frame, properties, values)

    def make_property_entries(self, frame, properties, values, compact=False):
        entries = {}
        if compact:
            frame.columnconfigure(1, weight=1)
            for row, prop in enumerate(properties):
                hint = prop.describe()
                if hint == "str":
                    hint = ""
                label_text = prop.name + ("*" if prop.required else "") + (f" ({hint})" if hint else "")
                ttk.Label(frame, text=label_text, wraplength=230, justify="left").grid(
                    row=row, column=0, sticky="w", padx=(4, 6), pady=1
                )
                variable = tk.StringVar(value=values.get(prop.name, ""))
                if prop.choices:
                    widget = ttk.Combobox(
                        frame, textvariable=variable, values=list(prop.choices),
                        state="readonly", width=18,
                    )
                else:
                    widget = ttk.Entry(frame, textvariable=variable, width=12)
                widget.grid(row=row, column=1, sticky="w", pady=1)
                entries[prop.name] = (variable, prop)
            return entries
        frame.columnconfigure(1, weight=1)
        for row, prop in enumerate(properties):
            hint = prop.describe()
            if hint == "str":
                hint = ""
            label_text = prop.name + ("*" if prop.required else "") + (f" ({hint})" if hint else "")
            ttk.Label(frame, text=label_text, wraplength=260, justify="left").grid(
                row=row, column=0, sticky="w", padx=(0, 8), pady=2
            )
            variable = tk.StringVar(value=values.get(prop.name, ""))
            if prop.choices:
                ttk.Combobox(frame, textvariable=variable, values=list(prop.choices), width=38).grid(row=row, column=1, sticky="w", pady=2)
            else:
                ttk.Entry(frame, textvariable=variable, width=40).grid(row=row, column=1, sticky="w", pady=2)
            entries[prop.name] = (variable, prop)
        return entries

    def remember_property_values(self):
        for name, (variable, prop) in self.entries.items():
            if variable.get():
                self.prop_values[name] = variable.get()

    def refresh_suggestions(self):
        if self.kind.get() != "node" or self.is_editing("node"):
            self.hide_suggestions()
            return
        self.suggestion_panel.show(
            self.selected_labels,
            footer=lambda frame: ttk.Button(
                frame, text="Add node with relationship(s)", command=lambda: self.add_node(True)
            ).pack(anchor="w", padx=6, pady=4),
        )

    def hide_suggestions(self):
        self.suggestion_panel.hide()

    def collect_suggested_relationships(self):
        return self.suggestion_panel.collect()

    def collect_properties(self):
        props = {}
        for name, (variable, prop) in self.entries.items():
            value = variable.get().strip()
            if not value:
                if prop.required:
                    raise ValueError(f"'{name}' is required")
                continue
            try:
                props[name] = parse_value(value, prop)
            except ValueError as error:
                raise ValueError(f"'{name}': {error}") from None
        return props

    def add_node(self, with_relationships=False):
        self.selected_labels = [self.label_list.get(i) for i in self.label_list.curselection()]
        if not self.selected_labels:
            self.status.set("Select at least one label")
            return
        try:
            props = self.collect_properties()
            suggested = self.collect_suggested_relationships() if with_relationships else []
        except ValueError as error:
            self.status.set(f"Node not added: {error}")
            return
        candidate = {"id": None, "labels": tuple(self.selected_labels), "props": props}
        identity = node_identity(candidate, self.ontology())
        if identity is not None:
            for other in self.nodes:
                if node_identity(other, self.ontology()) == identity:
                    label, names, values = identity
                    shown = ", ".join(f"{name}='{format_value(value)}'" for name, value in zip(names, values))
                    self.status.set(
                        f"Node not added: {label} requires a unique value for {shown} "
                        f"(already used by {self.node_title(other)})"
                    )
                    return
        node_ids_before, rel_ids_before = self.visible_snapshot()
        identifier = f"n{self.next_id}"
        self.next_id += 1
        added_labels = tuple(self.selected_labels)
        self.nodes.append({"id": identifier, "labels": added_labels, "props": props})
        for rel_type, side, other_id, rel_props in suggested:
            if side == "source":
                self.relationships.append({"source": identifier, "type": rel_type.name, "target": other_id, "props": rel_props})
            else:
                self.relationships.append({"source": other_id, "type": rel_type.name, "target": identifier, "props": rel_props})
        self.mark_new_items_visible(node_ids_before, rel_ids_before)
        self.refresh_tree()
        if suggested:
            self.status.set(f"Added {identifier} with {len(suggested)} relationship(s)")
        else:
            self.status.set(f"Added {identifier}")
        self.prop_values = {}
        self.entries = {}
        self.suggestion_panel.clear()
        self.on_labels_change()
        folder = props.get("folder")
        if "Project" in added_labels and folder:
            self.import_project_folder_notes(folder, project_id=identifier)

    def save_node(self):
        node = self.editing[1]
        self.selected_labels = [self.label_list.get(i) for i in self.label_list.curselection()]
        if not self.selected_labels:
            self.status.set("Select at least one label")
            return
        try:
            props = self.collect_properties()
        except ValueError as error:
            self.status.set(f"Changes not saved: {error}")
            return
        labels = tuple(self.selected_labels)
        candidate = {**node, "labels": labels, "props": props}
        identity = node_identity(candidate, self.ontology())
        if identity is not None:
            for other in self.nodes:
                if other is node:
                    continue
                if node_identity(other, self.ontology()) == identity:
                    label, names, values = identity
                    shown = ", ".join(f"{name}='{format_value(value)}'" for name, value in zip(names, values))
                    self.status.set(
                        f"Changes not saved: {label} requires a unique value for {shown} "
                        f"(already used by {self.node_title(other)})"
                    )
                    return
        if labels != node["labels"]:
            problem = self.label_change_problem(node, labels)
            if problem:
                self.status.set(f"Changes not saved: {problem}")
                return
        old_title = self.node_title(node)
        new_title = self.node_title({**node, "labels": labels, "props": props})
        linked = self.relationships_of(node)
        if linked and (labels != node["labels"] or new_title != old_title):
            shown = "\n".join(self.describe_relationship(rel) for rel in linked[:5])
            if len(linked) > 5:
                shown += f"\n... and {len(linked) - 5} more"
            if not messagebox.askyesno(
                "Edit existing node",
                f"This replaces the existing node {old_title} with {new_title}.\n\n"
                f"It does not add a new node. Its {len(linked)} relationship(s) now show it this way:\n\n"
                f"{shown}\n\nMake this change?",
            ):
                self.status.set("No changes made")
                return
        old_name = node["props"].get("name")
        node["labels"] = labels
        node["props"] = props
        owner = getattr(self.app, "owner", None) or {}
        if owner.get("type") == "person" and owner.get("name") == old_name:
            updates = {}
            if "Person" in labels and props.get("name"):
                owner["name"] = props["name"]
                updates["owner"] = owner
                odb = getattr(self.app, "owner_databases", None)
                if isinstance(odb, dict):
                    old_key = f"person:{old_name}"
                    if old_key in odb:
                        odb[f"person:{owner['name']}"] = odb.pop(old_key)
                        updates["owner_databases"] = odb
            else:
                self.app.owner = {"type": "app"}
                updates["owner"] = self.app.owner
            try:
                save_settings(SETTINGS_FILE, updates)
            except OSError:
                pass
        self.editing = None
        if self.lazy_view:
            self.shown_node_ids.add(node["id"])
        self.refresh_tree()
        self.status.set(f"Saved changes to {self.node_title(node)}")
        self.prop_values = {}
        self.entries = {}
        self.build_form()

    def build_relationship_form(self, ontology):
        self.relationships_available = list(ontology.relationship_types)
        choices = [rel_line(rt) for rt in self.relationships_available]
        ttk.Label(self.form, text="Relationship type").grid(row=0, column=0, sticky="w", pady=2)
        self.rel_combo = ttk.Combobox(self.form, state="readonly", values=choices, textvariable=self.rel_choice, width=40)
        if self.rel_index is not None and self.rel_index < len(choices):
            self.rel_combo.current(self.rel_index)
        else:
            self.rel_choice.set("")
        self.rel_combo.grid(row=0, column=1, sticky="w", pady=2)
        self.rel_combo.bind("<<ComboboxSelected>>", self.on_rel_change)
        self.endpoint_frame = ttk.Frame(self.form)
        self.endpoint_frame.grid(row=1, column=0, columnspan=2, sticky="w", padx=16)
        self.rel_props_frame = ttk.Frame(self.form)
        self.rel_props_frame.grid(row=2, column=0, columnspan=2, sticky="w", padx=16)
        if self.is_editing("relationship"):
            buttons = ttk.Frame(self.form)
            buttons.grid(row=3, column=0, sticky="w", pady=4)
            ttk.Button(buttons, text="Save changes", command=self.save_relationship).pack(side="left")
            ttk.Button(buttons, text="Cancel", command=self.cancel_editing).pack(side="left", padx=4)
        else:
            ttk.Button(self.form, text="Add relationship", command=self.add_relationship).grid(row=3, column=0, sticky="w", pady=4)
        self.rel_entries = {}
        self.entries = {}
        self.entries_owner = "relationship"
        self.hide_suggestions()
        self.on_rel_change()

    def current_relationship(self):
        index = self.rel_combo.current()
        if index < 0:
            return None
        return self.relationships_available[index]

    def on_rel_change(self, event=None):
        if event is not None:
            if not self.is_editing("relationship"):
                self.from_choice.set("")
                self.to_choice.set("")
            for name, (variable, prop) in self.entries.items():
                if variable.get():
                    self.rel_prop_values[name] = variable.get()
        for child in self.endpoint_frame.winfo_children():
            child.destroy()
        for child in self.rel_props_frame.winfo_children():
            child.destroy()
        self.rel_entries = {}
        rel_type = self.current_relationship()
        if rel_type is None:
            return
        self.rel_index = self.rel_combo.current()
        for column, (title, label, variable) in enumerate(
            (
                ("From", rel_type.source, self.from_choice),
                ("To", rel_type.target, self.to_choice),
            )
        ):
            matching = [self.node_title(node) for node in self.nodes if label in node["labels"]]
            ttk.Label(self.endpoint_frame, text=f"{title} ({label})").grid(row=0, column=column * 2, padx=(0, 4))
            combo = ttk.Combobox(
                self.endpoint_frame,
                state="readonly" if matching else "disabled",
                values=matching,
                textvariable=variable,
                width=36,
            )
            combo.grid(row=1, column=column * 2 + 1, padx=(0, 16), pady=2)
            if variable.get() not in matching:
                owner_title = self.owner_person_title()
                if label == "Person" and not self.is_editing("relationship") and owner_title in matching:
                    variable.set(owner_title)
                else:
                    variable.set("")
        if rel_type.properties:
            ttk.Label(self.rel_props_frame, text="Properties").pack(anchor="w")
            self.build_property_entries(self.rel_props_frame, rel_type.properties, self.rel_prop_values, "relationship")

    def node_title(self, node):
        ontology = self.ontology()
        for label in node["labels"]:
            try:
                node_type = ontology.node_type(label)
            except KeyError:
                continue
            for prop in node_type.properties:
                if prop.required and node["props"].get(prop.name):
                    return f"{node['id']}: {format_value(node['props'][prop.name])} ({label})"
        labels = "/".join(node["labels"])
        return f"{node['id']}: {labels}"

    def read_relationship_fields(self):
        rel_type = self.current_relationship()
        if rel_type is None:
            raise ValueError("Select a relationship type")
        from_id = self.selected_node_id(self.from_choice)
        to_id = self.selected_node_id(self.to_choice)
        if from_id is None or to_id is None:
            raise ValueError(
                f"Select a '{rel_type.source}' node for From and a '{rel_type.target}' node for To"
            )
        props = self.collect_properties()
        return from_id, rel_type.name, to_id, props

    def add_relationship(self):
        try:
            from_id, rel_name, to_id, props = self.read_relationship_fields()
        except ValueError as error:
            self.status.set(f"Relationship not added: {error}")
            return
        node_ids_before, rel_ids_before = self.visible_snapshot()
        self.relationships.append({"source": from_id, "type": rel_name, "target": to_id, "props": props})
        self.mark_new_items_visible(node_ids_before, rel_ids_before)
        self.refresh_tree()
        self.status.set(f"Added {from_id} -[{rel_name}]-> {to_id}")
        self.entries = {}
        self.rel_prop_values = {}
        self.from_choice.set("")
        self.to_choice.set("")
        self.rel_index = None
        self.build_form()

    def save_relationship(self):
        rel = self.editing[1]
        try:
            from_id, rel_name, to_id, props = self.read_relationship_fields()
        except ValueError as error:
            self.status.set(f"Changes not saved: {error}")
            return
        if (from_id, rel_name, to_id) != (rel["source"], rel["type"], rel["target"]):
            new = {"source": from_id, "type": rel_name, "target": to_id, "props": props}
            if not messagebox.askyesno(
                "Edit existing relationship",
                f"This replaces the existing relationship\n{self.describe_relationship(rel)}\n\nwith\n"
                f"{self.describe_relationship(new)}\n\nIt does not add a new relationship. Make this change?",
            ):
                self.status.set("No changes made")
                return
        rel.update({"source": from_id, "type": rel_name, "target": to_id, "props": props})
        self.editing = None
        if self.lazy_view:
            self.shown_node_ids.update((from_id, to_id))
            if id(rel) not in self._extra_shown_rel_ids:
                self.extra_shown_relationships.append(rel)
                self._extra_shown_rel_ids.add(id(rel))
        self.refresh_tree()
        self.status.set(f"Saved changes to {self.describe_relationship(rel)}")
        self.entries = {}
        self.rel_prop_values = {}
        self.from_choice.set("")
        self.to_choice.set("")
        self.build_form()

    def selected_node_id(self, variable):
        value = variable.get()
        return value.split(":", 1)[0] if value else None

    def node_by_id(self, identifier):
        for node in self.nodes:
            if node["id"] == identifier:
                return node
        return None

    def restore_canvas_scroll(self, scroll_top):
        """Keep the Data page from jumping when a row click rebuilds its widgets."""
        if not hasattr(self, "canvas"):
            return
        self.canvas.update_idletasks()
        bbox = self.canvas.bbox("all")
        total_height = (bbox[3] - bbox[1]) if bbox else self.content.winfo_height()
        if total_height > 0:
            self.canvas.yview_moveto(max(0.0, scroll_top) / total_height)

    def on_item_select(self, event=None):
        if self._suspend_tree_select:
            return
        selection = self.tree.selection()
        if not selection:
            return
        scroll_top = self.canvas.canvasy(0)
        try:
            kind, _, ref = selection[-1].partition(":")
            if kind == "node":
                node = self.node_by_id(ref)
                if node is None:
                    return
                self.editing = ("node", node)
                self.kind.set("node")
                self.entries = {}
                self.selected_labels = list(node["labels"])
                self.prop_values = {name: format_value(value) for name, value in node["props"].items()}
                self.build_form()
                self.status.set(f"Editing {self.node_title(node)}. Change its values, then choose Save changes or Cancel.")
                self.expand_node_for_lazy_view(ref)
            else:
                index = int(ref)
                if index >= len(self.relationships):
                    return
                rel = self.relationships[index]
                self.editing = ("relationship", rel)
                self.kind.set("relationship")
                self.entries = {}
                self.rel_prop_values = {name: format_value(value) for name, value in rel["props"].items()}
                self.from_choice.set(self.node_title(self.node_by_id(rel["source"])))
                self.to_choice.set(self.node_title(self.node_by_id(rel["target"])))
                self.rel_index = self.relationship_index(rel)
                if self.rel_index is None:
                    self.cancel_editing()
                    self.status.set(f"{self.describe_relationship(rel)} is not allowed by the current ontology, so it cannot be edited")
                    return
                self.build_form()
                self.status.set(f"Editing {self.describe_relationship(rel)}. Change its values, then choose Save changes or Cancel.")
        finally:
            self.restore_canvas_scroll(scroll_top)

    def on_tree_press(self, event):
        self._press_selection = tuple(self.tree.selection())

    def on_tree_click(self, event):
        if event.state & 0x0001 or event.state & 0x0004:  # Shift or Control held for multi-select
            return
        row = self.tree.identify_row(event.y)
        if row and row in self._press_selection and self.tree.selection() == (row,):
            self.on_item_select()

    def relationship_index(self, rel):
        source = self.node_by_id(rel["source"])
        target = self.node_by_id(rel["target"])
        if source is None or target is None:
            return None
        prop_names = set(rel["props"])
        best_index = None
        best_score = None
        for index, rt in enumerate(self.ontology().relationship_types):
            if rt.name == rel["type"] and rt.source in source["labels"] and rt.target in target["labels"]:
                rt_prop_names = {p.name for p in rt.properties}
                score = 2 * len(prop_names - rt_prop_names) + len(rt_prop_names - prop_names)
                if best_score is None or score < best_score:
                    best_index, best_score = index, score
        return best_index

    def update_filter_tabs(self):
        selected = self.filter_label
        for child in self.filter_inner.winfo_children():
            child.destroy()
        self.filter_labels = ["All"] + [nt.name for nt in self.ontology().node_types]
        for name in self.filter_labels:
            ttk.Radiobutton(
                self.filter_inner,
                text=name,
                value=name,
                variable=self.filter_var,
                command=self.on_filter_change,
                style="Toolbutton",
            ).pack(side="left", padx=1, pady=2)
        if selected not in self.filter_labels:
            selected = "All"
        self.filter_var.set(selected)
        self.filter_label = None if selected == "All" else selected

    def on_filter_change(self, event=None):
        value = self.filter_var.get()
        self.filter_label = None if value == "All" else value
        self.refresh_tree()
        if self.lazy_view and self.filter_label == "Resource" and not self.tree.get_children():
            self.status.set(
                "Resources appear when you click a node in the All view that connects to them, "
                "or use 'Load full database'."
            )

    def on_filter_wheel(self, event):
        self.filter_canvas.xview_scroll(-1 if event.delta > 0 else 1, "units")

    def node_is_shown(self, node):
        if not self.lazy_view:
            return True
        if "Resource" not in node["labels"]:
            return True
        return node["id"] in self.shown_node_ids or node["id"] in self.expanded_node_ids

    def relationship_is_shown(self, rel):
        if not self.lazy_view:
            return True
        if rel["source"] in self.expanded_node_ids or rel["target"] in self.expanded_node_ids:
            return True
        return id(rel) in self._extra_shown_rel_ids

    def set_lazy_view(self, lazy=True):
        """Switch between the compact lazy Data view and the full all-rows view."""
        self.lazy_view = lazy
        self.expanded_node_ids.clear()
        self.shown_node_ids.clear()
        self.extra_shown_relationships.clear()
        self._extra_shown_rel_ids.clear()
        if hasattr(self, "data_label"):
            if lazy:
                self.data_label.configure(
                    text="Data (click a node to show its relationships and linked resources and open editor above):"
                )
            else:
                self.data_label.configure(text="Data (click a row to load it into the form for editing):")

    def expand_node_for_lazy_view(self, node_id):
        """When a node is clicked in lazy view, show its relationships and linked nodes."""
        if not self.lazy_view or node_id in self.expanded_node_ids:
            return
        self.expanded_node_ids.add(node_id)
        node = self.node_by_id(node_id)
        if node is None:
            return
        rels = self.relationships_of(node)
        for rel in rels:
            self.shown_node_ids.add(rel["source"])
            self.shown_node_ids.add(rel["target"])
        if not rels:
            return
        was_suspended = self._suspend_tree_select
        self._suspend_tree_select = True
        try:
            self.refresh_tree()
            iid = f"node:{node_id}"
            if self.tree.exists(iid):
                self.tree.selection_set(iid)
                self.tree.focus(iid)
                self.tree.see(iid)
        finally:
            self._suspend_tree_select = was_suspended

    def mark_new_items_visible(self, node_ids_before, rel_ids_before):
        """In lazy view, show nodes and relationships just added/imported by the user."""
        if not self.lazy_view:
            return
        for node in self.nodes:
            if node["id"] not in node_ids_before:
                self.shown_node_ids.add(node["id"])
        for rel in self.relationships:
            rel_id = id(rel)
            if rel_id not in rel_ids_before and rel_id not in self._extra_shown_rel_ids:
                self.extra_shown_relationships.append(rel)
                self._extra_shown_rel_ids.add(rel_id)
                self.shown_node_ids.add(rel["source"])
                self.shown_node_ids.add(rel["target"])

    def visible_snapshot(self):
        return {node["id"] for node in self.nodes}, {id(rel) for rel in self.relationships}

    def refresh_tree(self):
        if not hasattr(self, "tree"):
            return
        if self.lazy_view:
            current_node_ids = {node["id"] for node in self.nodes}
            self.expanded_node_ids &= current_node_ids
            self.shown_node_ids &= current_node_ids
            current_rel_ids = {id(rel) for rel in self.relationships}
            self.extra_shown_relationships = [
                rel for rel in self.extra_shown_relationships if id(rel) in current_rel_ids
            ]
            self._extra_shown_rel_ids = {id(rel) for rel in self.extra_shown_relationships}
        selected = self.filter_label
        nodes_by_id = {node["id"]: node for node in self.nodes}
        titles = {}

        def title_of(node):
            title = titles.get(node["id"])
            if title is None:
                title = self.node_title(node)
                titles[node["id"]] = title
            return title

        was_suspended = self._suspend_tree_select
        self._suspend_tree_select = True
        try:
            self.tree.delete(*self.tree.get_children())
            for node in self.nodes:
                if self.lazy_view and not self.node_is_shown(node):
                    continue
                if selected is not None and selected not in node["labels"]:
                    continue
                self.tree.insert("", "end", iid=f"node:{node['id']}", values=("Node", title_of(node)))
            for index, rel in enumerate(self.relationships):
                if self.lazy_view and not self.relationship_is_shown(rel):
                    continue
                source = nodes_by_id.get(rel["source"])
                target = nodes_by_id.get(rel["target"])
                if source is None or target is None:
                    continue
                if selected is not None and selected not in source["labels"] and selected not in target["labels"]:
                    continue
                text = f"{title_of(source)} -[{rel['type']}]-> {title_of(target)}"
                if rel["props"]:
                    text += " {" + ", ".join(f"{name}={format_value(value)}" for name, value in rel["props"].items()) + "}"
                self.tree.insert("", "end", iid=f"rel:{index}", values=("Relationship", text))
        finally:
            self._suspend_tree_select = was_suspended

    def delete_selected(self):
        selection = self.tree.selection()
        if not selection:
            return
        items = [str(self.tree.item(iid, "values")[1]) for iid in selection]
        shown = "\n".join(items[:5]) + (f"\n... and {len(items) - 5} more" if len(items) > 5 else "")
        if not messagebox.askyesno("Delete selected", f"Delete {len(selection)} item(s)?\n\n{shown}"):
            return
        removed_nodes = set()
        removed_rels = set()
        for item in selection:
            kind, _, ref = item.partition(":")
            if kind == "node":
                removed_nodes.add(ref)
            else:
                removed_rels.add(int(ref))
        self.nodes = [n for n in self.nodes if n["id"] not in removed_nodes]
        self.relationships = [r for i, r in enumerate(self.relationships) if i not in removed_rels and r["source"] not in removed_nodes and r["target"] not in removed_nodes]
        self.refresh_tree()
        self.status.set(f"Deleted {len(selection)} item(s)")
        if self.editing is not None and self.editing[1] not in (self.nodes if self.editing[0] == "node" else self.relationships):
            self.cancel_editing()
        if self.kind.get() == "relationship" and hasattr(self, "rel_combo"):
            self.on_rel_change()

    def relationships_of(self, node):
        return [rel for rel in self.relationships if node["id"] in (rel["source"], rel["target"])]

    def label_change_problem(self, node, new_labels):
        for rel in self.relationships_of(node):
            pairs = []
            if rel["source"] == node["id"]:
                other = self.node_by_id(rel["target"])
                if other is not None:
                    pairs.append((new_labels, other["labels"]))
            if rel["target"] == node["id"]:
                other = self.node_by_id(rel["source"])
                if other is not None:
                    pairs.append((other["labels"], new_labels))
            for source_labels, target_labels in pairs:
                allowed = any(
                    rt.name == rel["type"] and rt.source in source_labels and rt.target in target_labels
                    for rt in self.ontology().relationship_types
                )
                if not allowed:
                    return (
                        f"{self.describe_relationship(rel)} is not allowed by the ontology for "
                        f"a node labelled {'/'.join(new_labels)}. Change or delete that relationship first."
                    )
        return None

    def validate_data(self):
        ontology = self.ontology()
        labels = [nt.name for nt in ontology.node_types]
        seen = {}
        for node in self.nodes:
            for label in node["labels"]:
                if label not in labels:
                    raise ValueError(f"{self.node_title(node)}: label '{label}' is not in the ontology")
                for prop in ontology.node_type(label).properties:
                    if prop.required and not node["props"].get(prop.name):
                        raise ValueError(f"{self.node_title(node)}: '{prop.name}' is required")
                    check_type(self.node_title(node), prop, node["props"].get(prop.name))
            identity = node_identity(node, ontology)
            if identity is not None:
                other = seen.get(identity)
                if other is not None:
                    label, names, values = identity
                    shown = ", ".join(f"{name}='{format_value(value)}'" for name, value in zip(names, values))
                    raise ValueError(
                        f"{self.node_title(node)} conflicts with {self.node_title(other)}: "
                        f"{label} requires a unique value for {shown}"
                    )
                seen[identity] = node
        nodes_by_id = {node["id"]: node for node in self.nodes}
        for rel in self.relationships:
            source = nodes_by_id.get(rel["source"])
            target = nodes_by_id.get(rel["target"])
            allowed = [
                rt for rt in ontology.relationship_types
                if rt.name == rel["type"] and rt.source in source["labels"] and rt.target in target["labels"]
            ]
            if not allowed:
                raise ValueError(f"{self.describe_relationship(rel, nodes_by_id)} is not allowed by the ontology")
            if len(allowed) == 1:
                self.check_relationship_props(rel, allowed[0], nodes_by_id)
                continue
            # A node with several labels (for example Activity + Topic) can match more than
            # one relationship definition. Accept the edge when any matching definition fits
            # its properties; otherwise report the problem from the closest definition.
            best_score = None
            best_error = None
            for rt in allowed:
                try:
                    self.check_relationship_props(rel, rt, nodes_by_id)
                    best_error = None
                    break
                except ValueError as error:
                    prop_names = set(rel["props"])
                    rt_names = {p.name for p in rt.properties}
                    missing = sum(
                        1 for p in rt.properties if p.required and not rel["props"].get(p.name)
                    )
                    score = (missing, 2 * len(prop_names - rt_names) + len(rt_names - prop_names))
                    if best_score is None or score < best_score:
                        best_score, best_error = score, error
            if best_error is not None:
                raise best_error

    def check_relationship_props(self, rel, rel_type, nodes_by_id=None):
        description = self.describe_relationship(rel, nodes_by_id)
        for prop in rel_type.properties:
            if prop.required and not rel["props"].get(prop.name):
                raise ValueError(f"{description}: '{prop.name}' is required")
            check_type(description, prop, rel["props"].get(prop.name))

    def describe_relationship(self, rel, nodes_by_id=None):
        if nodes_by_id is None:
            source = self.node_by_id(rel["source"])
            target = self.node_by_id(rel["target"])
        else:
            source = nodes_by_id.get(rel["source"])
            target = nodes_by_id.get(rel["target"])
        text = f"{self.node_title(source)} -[{rel['type']}]-> {self.node_title(target)}"
        if rel["props"]:
            text += " {" + ", ".join(f"{name}={format_value(value)}" for name, value in rel["props"].items()) + "}"
        return text

    def refresh_account_import_label(self, snapshot=None):
        bridge = getattr(self.app, "account_bridge", None)
        pending = 0
        if bridge is not None:
            snap = snapshot if snapshot is not None else bridge.snapshot()
            pending = int(snap.get("pendingBatches") or 0)
        if pending:
            self.account_import_label.set(
                f"Review data collected by the browser extension ({pending} waiting)"
            )
        else:
            self.account_import_label.set("Review data collected by the browser extension")

    def ensure_account_import_ontology_file(self):
        """Add account-import graph fields/relationships to the active ontology if needed."""
        ontology = self.ontology()
        upgraded, changed = account_import.ensure_account_import_ontology(ontology)
        if changed:
            upgraded.validate()
            save_file(upgraded, DATA_FILE)
            self.app.ontology = upgraded
            editor = getattr(self.app, "editor_tab", None)
            if editor is not None:
                editor.show(upgraded)
                editor.saved_text = editor.editor_text()
            settings_tab = getattr(self.app, "settings_tab", None)
            if settings_tab is not None:
                settings_tab.refresh()
        return changed

    def migrate_account_import_nodes(self, refresh=True, announce=True):
        """Migrate legacy imported product nodes and purchase links in memory."""
        migrated = account_import.migrate_legacy_product_nodes(self.nodes, self.relationships)
        if migrated["nodesMigrated"] or migrated["relationshipsMigrated"]:
            if refresh:
                self.refresh_tree()
            if announce:
                self.status.set(account_migration_text(migrated))
        return migrated

    def ensure_account_import_ontology(self):
        """Upgrade the ontology and migrate legacy account-import data."""
        changed = self.ensure_account_import_ontology_file()
        migrated = self.migrate_account_import_nodes(refresh=True, announce=False)
        if migrated["nodesMigrated"] or migrated["relationshipsMigrated"]:
            self.status.set(account_migration_text(migrated))
            return True
        return changed

    def open_account_import_review(self):
        bridge = getattr(self.app, "account_bridge", None)
        if bridge is None or not bridge.pending_batches():
            messagebox.showinfo(
                "Review collected account data",
                "No collected data is waiting.\n\nStart a flow in the browser extension runner, "
                "or use Settings → Import batch file... to load a saved batch.",
                parent=self,
            )
            return None
        existing = getattr(self, "account_import_dialog", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.destroy()
            except tk.TclError:
                pass
        self.account_import_dialog = AccountImportReviewDialog(self.app, self)
        return self.account_import_dialog

    def import_browsing_history(self):
        path = filedialog.askopenfilename(
            title="Select Edge browsing history CSV",
            filetypes=[("CSV", "*.csv"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            self.import_history(path)
        except (OSError, ValueError, csv.Error) as error:
            messagebox.showerror("Import browsing history", f"Could not import {Path(path).name}: {error}")

    def import_bookmarks(self):
        path = filedialog.askopenfilename(
            title="Select Firefox bookmarks JSON backup",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            self.import_bookmark_json(path)
        except (OSError, ValueError) as error:
            messagebox.showerror("Import bookmarks", f"Could not import {Path(path).name}: {error}")

    def import_bookmark_json(self, path):
        bookmarks_by_url, occurrences = parse_firefox_bookmarks(path)
        db_file = self.database_file()
        loaded_db = False
        if not self.nodes and not self.relationships and db_file.exists():
            try:
                self.read_database()
            except (ValueError, sqlite3.Error, OSError) as error:
                self.status.set(f"Not imported: could not load {db_file.name} first ({error})")
                return
            loaded_db = True
        person_id = self.automatic_person_id()
        node_ids_before, rel_ids_before = self.visible_snapshot()
        new, updated, unchanged, interactions, self.next_id = merge_firefox_bookmarks(
            self.nodes,
            self.relationships,
            bookmarks_by_url,
            occurrences,
            self.next_id,
            person_id=person_id,
        )
        self.mark_new_items_visible(node_ids_before, rel_ids_before)
        if self.editing is not None or self.entries:
            self.cancel_editing()
        self.refresh_tree()
        prefix = self.loaded_database_prefix(db_file, loaded_db)
        person_note = "" if person_id is not None else " No Person node found, so no INTERACTION relationships were created."
        self.status.set(
            f"{prefix}Imported {len(occurrences)} bookmarks ({len(bookmarks_by_url)} unique bookmarked URLs): "
            f"{new} new resources, {updated} updated, {unchanged} unchanged (type='bookmark'), "
            f"{interactions} INTERACTION relationships (kind='bookmarked') created.{person_note} "
            "Use Save changes to database to keep them."
        )
        self.mark_generation_data_changed()

    def open_notes_import(self):
        selection = self.ask_note_sources()
        if not selection or not selection[0]:
            return
        paths, recursive, project_id = selection
        try:
            self.import_notes(paths, recursive=recursive, project_id=project_id)
        except (OSError, ValueError) as error:
            messagebox.showerror("Import notes", f"Could not import notes: {error}")

    def open_takeout_import(self):
        path = filedialog.askopenfilename(
            title="Select Google Takeout ZIP archive",
            filetypes=[("ZIP archive", "*.zip"), ("All files", "*.*")],
        )
        if not path:
            return
        self.open_takeout_preview_dialog(path)

    def open_takeout_preview_dialog(self, archive_path):
        if getattr(self, "takeout_dialog", None) is not None:
            try:
                if self.takeout_dialog.winfo_exists():
                    self.takeout_dialog.close()
            except tk.TclError:
                pass
        self.takeout_dialog = TakeoutPreviewDialog(self.app, self, archive_path)
        return self.takeout_dialog

    def ensure_ontology_resource_type_choice(self, choice):
        """Add a Resource.type choice if missing, saving the updated ontology file.

        Returns True when the ontology was changed. Existing ontology content is preserved.
        """
        ontology = self.ontology()
        try:
            resource = ontology.node_type("Resource")
        except KeyError:
            raise ValueError("The current ontology has no Resource node type")
        try:
            type_prop = next(prop for prop in resource.properties if prop.name == "type")
        except StopIteration:
            raise ValueError("The current ontology Resource node type has no 'type' property")
        if choice in type_prop.choices:
            return False
        if not type_prop.choices:
            # An empty choice list means unrestricted text: the choice is already allowed.
            return False
        new_prop = PropertyDef(
            type_prop.name, type_prop.type, type_prop.required,
            type_prop.low, type_prop.high, type_prop.unit,
            tuple(type_prop.choices) + (choice,),
        )
        new_props = tuple(new_prop if prop.name == "type" else prop for prop in resource.properties)
        new_resource = NodeType(resource.name, new_props)
        new_node_types = tuple(new_resource if nt.name == "Resource" else nt for nt in ontology.node_types)
        new_ontology = Ontology(new_node_types, ontology.relationship_types)
        new_ontology.validate()
        save_file(new_ontology, DATA_FILE)
        self.app.ontology = new_ontology
        editor = getattr(self.app, "editor_tab", None)
        if editor is not None:
            editor.show(new_ontology)
            editor.saved_text = editor.editor_text()
        settings_tab = getattr(self.app, "settings_tab", None)
        if settings_tab is not None:
            settings_tab.refresh()
        return True

    def ensure_ontology_phase2_additions(self):
        """Ensure the Resource 'channel' type, FOLLOWS and watched/liked INTERACTION kind exist."""
        ontology = self.ontology()
        changed = False
        node_types = []
        for nt in ontology.node_types:
            if nt.name == "Channel":
                changed = True
                continue
            if nt.name == "Resource":
                type_prop = next((prop for prop in nt.properties if prop.name == "type"), None)
                if type_prop is not None and type_prop.choices and "channel" not in type_prop.choices:
                    new_prop = PropertyDef(
                        type_prop.name, type_prop.type, type_prop.required,
                        type_prop.low, type_prop.high, type_prop.unit,
                        tuple(type_prop.choices) + ("channel",),
                    )
                    nt = NodeType(nt.name, tuple(new_prop if prop.name == "type" else prop for prop in nt.properties))
                    changed = True
            node_types.append(nt)
        relationship_types = []
        interaction_found = False
        follows_found = False
        for rt in ontology.relationship_types:
            if rt.name == "INTERACTION" and rt.source == "Person" and rt.target == "Resource":
                interaction_found = True
                kind_prop = next((prop for prop in rt.properties if prop.name == "kind"), None)
                if kind_prop is None:
                    new_props = tuple(rt.properties) + (
                        PropertyDef("kind", choices=("visit", "modified", "bookmarked", "watched", "liked")),
                    )
                    relationship_types.append(RelationshipType(rt.name, rt.source, rt.target, new_props))
                    changed = True
                else:
                    missing = tuple(value for value in ("watched", "liked") if value not in kind_prop.choices)
                    if missing:
                        new_props = tuple(
                            PropertyDef(
                                prop.name, prop.type, prop.required, prop.low, prop.high, prop.unit,
                                tuple(prop.choices) + missing,
                            ) if prop.name == "kind" else prop
                            for prop in rt.properties
                        )
                        relationship_types.append(RelationshipType(rt.name, rt.source, rt.target, new_props))
                        changed = True
                    else:
                        relationship_types.append(rt)
            elif rt.name == "FOLLOWS" and rt.source == "Person":
                if rt.target == "Channel":
                    changed = True
                    continue
                if rt.target == "Resource":
                    if follows_found:
                        changed = True
                        continue
                    follows_found = True
                relationship_types.append(rt)
            else:
                relationship_types.append(rt)
        if not interaction_found:
            relationship_types.append(RelationshipType(
                "INTERACTION", "Person", "Resource",
                (
                    PropertyDef("date", "date"),
                    PropertyDef("dateTime"),
                    PropertyDef("kind", choices=("visit", "modified", "bookmarked", "watched", "liked")),
                ),
            ))
            changed = True
        if not follows_found:
            relationship_types.append(RelationshipType(
                "FOLLOWS", "Person", "Resource",
                (
                    PropertyDef("watchCount", "int"),
                    PropertyDef("lastWatched", "date"),
                    PropertyDef("likedCount", "int"),
                ),
            ))
            changed = True
        if not changed:
            return False
        new_ontology = Ontology(tuple(node_types), tuple(relationship_types))
        new_ontology.validate()
        save_file(new_ontology, DATA_FILE)
        self.app.ontology = new_ontology
        editor = getattr(self.app, "editor_tab", None)
        if editor is not None:
            editor.show(new_ontology)
            editor.saved_text = editor.editor_text()
        settings_tab = getattr(self.app, "settings_tab", None)
        if settings_tab is not None:
            settings_tab.refresh()
        return True

    def ensure_ontology_phase4_additions(self):
        """Ensure the Place label, VISITED and SAVED relationships exist in the ontology."""
        ontology = self.ontology()
        changed = False
        node_types = list(ontology.node_types)
        if not any(nt.name == "Place" for nt in node_types):
            node_types.append(NodeType("Place", (
                PropertyDef("name", required=True),
                PropertyDef("address"),
                PropertyDef("category"),
                PropertyDef("url"),
                PropertyDef("lastVisited", "date"),
                PropertyDef("visitCount", "int"),
            )))
            changed = True
        relationship_types = list(ontology.relationship_types)
        if not any(
            rt.name == "VISITED" and rt.source == "Person" and rt.target == "Place"
            for rt in relationship_types
        ):
            relationship_types.append(RelationshipType(
                "VISITED", "Person", "Place",
                (
                    PropertyDef("count", "int"),
                    PropertyDef("first", "date"),
                    PropertyDef("last", "date"),
                ),
            ))
            changed = True
        if not any(
            rt.name == "SAVED" and rt.source == "Person" and rt.target == "Place"
            for rt in relationship_types
        ):
            relationship_types.append(RelationshipType("SAVED", "Person", "Place"))
            changed = True
        if not changed:
            return False
        new_ontology = Ontology(tuple(node_types), tuple(relationship_types))
        new_ontology.validate()
        save_file(new_ontology, DATA_FILE)
        self.app.ontology = new_ontology
        editor = getattr(self.app, "editor_tab", None)
        if editor is not None:
            editor.show(new_ontology)
            editor.saved_text = editor.editor_text()
        settings_tab = getattr(self.app, "settings_tab", None)
        if settings_tab is not None:
            settings_tab.refresh()
        return True

    def import_takeout_archive(self, archive_path, categories=None, options=None):
        """Import Phase 1/2/3/4 Google Takeout categories into the Data tab (not saved to DB yet)."""
        phase1_keys = tuple(key for key, _label, phase in takeout_import.CATEGORY_SPECS if phase == 1)
        phase2_keys = tuple(key for key, _label, phase in takeout_import.CATEGORY_SPECS if phase == 2)
        phase3_keys = tuple(key for key, _label, phase in takeout_import.CATEGORY_SPECS if phase == 3)
        phase4_keys = tuple(key for key, _label, phase in takeout_import.CATEGORY_SPECS if phase == 4)
        importable_keys = phase1_keys + phase2_keys + phase3_keys + phase4_keys
        requested = list(categories) if categories is not None else list(importable_keys)
        selected = [key for key in requested if key in importable_keys]
        selected_phase1 = [key for key in selected if key in phase1_keys]
        selected_phase2 = [key for key in selected if key in phase2_keys]
        selected_phase3 = [key for key in selected if key in phase3_keys]
        selected_phase4 = [key for key in selected if key in phase4_keys]
        skipped_later = [
            key for key in requested
            if key in takeout_import.CATEGORY_LABELS and key not in importable_keys
        ]
        if not selected:
            raise ValueError(
                "Select at least one Phase 1, Phase 2, Phase 3 or Phase 4 category "
                "(NotebookLM, Keep, Saved/Discover, Play Books, YouTube, Google News, "
                "Search queries, Chrome bookmarks/history, Maps places)"
            )
        payload = {
            "notebooklm": {"notebooks": []},
            "keep": [],
            "saved": {"links": [], "negatives": []},
            "books": [],
        }
        if selected_phase1:
            payload.update(takeout_import.phase1_payload(archive_path, selected_phase1))
        phase2 = {
            "youtube": {"channels": [], "videos": [], "excluded_ads": 0},
            "news": {"articles": []},
        }
        if selected_phase2:
            phase2_payload = takeout_import.phase2_payload(archive_path, selected_phase2, options=options)
            phase2["youtube"] = phase2_payload.get("youtube", phase2["youtube"])
            phase2["news"] = phase2_payload.get("news", phase2["news"])
        phase3 = {
            "search": {"queries": []},
            "chrome": {"bookmarks": [], "history": []},
        }
        if selected_phase3:
            phase3_payload = takeout_import.phase3_payload(archive_path, selected_phase3)
            phase3["search"] = phase3_payload.get("search", phase3["search"])
            phase3["chrome"] = phase3_payload.get("chrome", phase3["chrome"])
        phase4 = {"maps": {"places": [], "counts": {}, "warnings": []}}
        if selected_phase4:
            phase4_payload = takeout_import.phase4_payload(archive_path, selected_phase4)
            phase4["maps"] = phase4_payload.get("maps", phase4["maps"])
        today = date.today().isoformat()
        ontology_updated = False
        if "books" in selected_phase1 and payload.get("books"):
            ontology_updated = self.ensure_ontology_resource_type_choice("book") or ontology_updated
        needs_chat_choice = any(
            question.get("response")
            for notebook in payload.get("notebooklm", {}).get("notebooks", [])
            for question in notebook.get("questions", [])
            if isinstance(question, dict)
        )
        if needs_chat_choice:
            ontology_updated = self.ensure_ontology_resource_type_choice("chat") or ontology_updated
        if "youtube" in selected_phase2:
            ontology_updated = self.ensure_ontology_phase2_additions() or ontology_updated
        if "search" in selected_phase3 and phase3.get("search", {}).get("queries"):
            ontology_updated = self.ensure_ontology_resource_type_choice("searchQuery") or ontology_updated
        if "maps" in selected_phase4:
            ontology_updated = self.ensure_ontology_phase4_additions() or ontology_updated
        ontology = self.ontology()
        node_ids_before, rel_ids_before = self.visible_snapshot()
        current_identities = set()
        url_index = {}
        resource_urls_by_type = {}
        resource_names_by_type = {}
        existing_channels_by_url = {}
        existing_channels_by_name = {}
        existing_places_by_name = {}

        def norm_url(url):
            return str(url or "").strip().rstrip("/").lower()

        for existing in self.nodes:
            identity = node_identity(existing, ontology)
            if identity is not None:
                current_identities.add(repr(identity))
            props = existing.get("props") or {}
            url = props.get("url")
            if isinstance(url, str) and url.strip():
                url_index.setdefault(norm_url(url), existing)
            if "Resource" in existing["labels"]:
                resource_type = props.get("type")
                if isinstance(resource_type, str) and resource_type.strip():
                    resource_type = resource_type.strip()
                    if isinstance(url, str) and url.strip():
                        resource_urls_by_type.setdefault(resource_type, set()).add(norm_url(url))
                    rname = props.get("name")
                    if isinstance(rname, str) and rname.strip():
                        resource_names_by_type.setdefault(resource_type, set()).add(rname.strip().lower())
            if "Resource" in existing["labels"] and props.get("type") == "channel":
                if isinstance(url, str) and url.strip():
                    existing_channels_by_url.setdefault(norm_url(url), existing)
                cname = props.get("name")
                if isinstance(cname, str) and cname.strip():
                    existing_channels_by_name.setdefault(cname.strip().lower(), existing)
            if "Place" in existing["labels"]:
                pname = props.get("name")
                if isinstance(pname, str) and pname.strip():
                    existing_places_by_name.setdefault(pname.strip().lower(), existing)

        new_nodes = 0
        new_relationships = 0
        duplicates_skipped = 0
        category_counts = {}
        warnings = list(phase4.get("maps", {}).get("warnings", []))

        def unique_identity_props(labels, props):
            props = dict(props)
            candidate = {"id": None, "labels": tuple(labels), "props": props}
            identity = node_identity(candidate, ontology)
            if identity is None:
                return props
            _label, names, values = identity
            base_value = values[0] if values else ""
            base_text = base_value if isinstance(base_value, str) else str(base_value)
            prop_name = names[0] if names else "name"
            suffix = 2
            while repr(identity) in current_identities:
                props[prop_name] = f"{base_text} ({suffix})"
                candidate = {"id": None, "labels": tuple(labels), "props": props}
                identity = node_identity(candidate, ontology)
                suffix += 1
            return props

        def add_node(labels, props):
            nonlocal new_nodes
            labels = tuple(labels)
            props = unique_identity_props(labels, props)
            identifier = f"n{self.next_id}"
            self.next_id += 1
            node = {"id": identifier, "labels": labels, "props": props}
            self.nodes.append(node)
            identity = node_identity(node, ontology)
            if identity is not None:
                current_identities.add(repr(identity))
            url = props.get("url")
            if isinstance(url, str) and url.strip():
                url_index.setdefault(norm_url(url), node)
            if "Resource" in labels:
                resource_type = props.get("type")
                if isinstance(resource_type, str) and resource_type.strip():
                    resource_type = resource_type.strip()
                    if isinstance(url, str) and url.strip():
                        resource_urls_by_type.setdefault(resource_type, set()).add(norm_url(url))
                    rname = props.get("name")
                    if isinstance(rname, str) and rname.strip():
                        resource_names_by_type.setdefault(resource_type, set()).add(rname.strip().lower())
            if "Resource" in labels and props.get("type") == "channel":
                if isinstance(url, str) and url.strip():
                    existing_channels_by_url.setdefault(norm_url(url), node)
                cname = props.get("name")
                if isinstance(cname, str) and cname.strip():
                    existing_channels_by_name.setdefault(cname.strip().lower(), node)
            if "Place" in labels:
                pname = props.get("name")
                if isinstance(pname, str) and pname.strip():
                    existing_places_by_name.setdefault(pname.strip().lower(), node)
            new_nodes += 1
            return node

        def add_rel_unique(source_id, rel_type, target_id, props=None):
            nonlocal new_relationships
            props = dict(props or {})
            for rel in self.relationships:
                if rel["source"] == source_id and rel["type"] == rel_type and rel["target"] == target_id:
                    if rel_type == "INTERACTION":
                        if rel["props"].get("kind") == props.get("kind"):
                            return False
                    else:
                        return False
            self.relationships.append({
                "source": source_id, "type": rel_type, "target": target_id, "props": props,
            })
            new_relationships += 1
            return True

        def existing_resource_by_url(url):
            if not url:
                return None
            return url_index.get(norm_url(url))

        person_id = self.automatic_person_id()

        if "notebooklm" in selected:
            stats = {"notebooks": 0, "sources": 0, "artifacts": 0, "questions": 0, "chat_responses": 0}
            for notebook in payload.get("notebooklm", {}).get("notebooks", []):
                title = notebook.get("title") or "NotebookLM notebook"
                project = next(
                    (
                        n for n in self.nodes
                        if "Project" in n["labels"] and n["props"].get("name") == title
                    ),
                    None,
                )
                if project is None:
                    project = add_node(("Project",), {
                        "name": title,
                        "description": notebook.get("description") or "NotebookLM notebook imported from Google Takeout",
                    })
                    stats["notebooks"] += 1
                else:
                    duplicates_skipped += 1
                for source in notebook.get("sources", []):
                    resource = existing_resource_by_url(source.get("url"))
                    if resource is None:
                        resource = add_node(("Resource",), {
                            "name": source.get("title") or "Untitled source",
                            "url": source.get("url") or "",
                            "type": source.get("type") or "article",
                            "description": source.get("description") or "",
                            "savedDate": source.get("savedDate") or today,
                        })
                        stats["sources"] += 1
                    else:
                        duplicates_skipped += 1
                    add_rel_unique(project["id"], "HAS", resource["id"], {})
                for artifact in notebook.get("artifacts", []):
                    resource = existing_resource_by_url(artifact.get("url"))
                    if resource is None:
                        resource = add_node(("Resource",), {
                            "name": artifact.get("title") or "Untitled artifact",
                            "url": artifact.get("url") or "",
                            "type": artifact.get("type") or "article",
                            "description": artifact.get("description") or "",
                            "savedDate": artifact.get("savedDate") or today,
                        })
                        stats["artifacts"] += 1
                    else:
                        duplicates_skipped += 1
                    add_rel_unique(project["id"], "HAS", resource["id"], {})
                for question_entry in notebook.get("questions", []):
                    if isinstance(question_entry, str):
                        question_entry = {"prompt": question_entry, "promptType": "user"}
                    prompt = str(question_entry.get("prompt") or "").strip() or f"NotebookLM chat about {title}"
                    prompt_type = question_entry.get("promptType") or "user"
                    question = next(
                        (
                            n for n in self.nodes
                            if "Question" in n["labels"] and n["props"].get("is") == prompt
                        ),
                        None,
                    )
                    if question is None:
                        question = add_node(("Question",), {"is": prompt, "promptType": prompt_type})
                        stats["questions"] += 1
                    else:
                        duplicates_skipped += 1
                        if "promptType" not in question["props"]:
                            question["props"]["promptType"] = prompt_type
                    add_rel_unique(question["id"], "ABOUT", project["id"], {})
                    response = str(question_entry.get("response") or "").strip()
                    if response:
                        chat_url = question_entry.get("chat_url") or ""
                        chat_resource = existing_resource_by_url(chat_url)
                        if chat_resource is None:
                            chat_resource = add_node(("Resource",), {
                                "name": question_entry.get("chat_title") or f"NotebookLM chat response: {prompt[:60]}",
                                "url": chat_url,
                                "type": "chat",
                                "description": response[:20000],
                                "savedDate": question_entry.get("savedDate") or today,
                            })
                            stats["chat_responses"] += 1
                        else:
                            duplicates_skipped += 1
                            if norm_url(chat_url).startswith("notebooklm://"):
                                chat_resource["props"]["description"] = response[:20000]
                        add_rel_unique(chat_resource["id"], "ANSWERS", question["id"], {})
            category_counts["notebooklm"] = stats

        if "keep" in selected:
            stats = {"notes": 0, "created_links": 0}
            for note in payload.get("keep", []):
                url = note.get("url") or ""
                resource = existing_resource_by_url(url)
                if resource is None:
                    resource = add_node(("Resource",), {
                        "name": note.get("title") or "Untitled keep note",
                        "url": url,
                        "type": "notes",
                        "description": note.get("text") or "",
                        "savedDate": note.get("savedDate") or today,
                    })
                    stats["notes"] += 1
                else:
                    duplicates_skipped += 1
                    if norm_url(url).startswith("keep://"):
                        resource["props"]["description"] = note.get("text") or resource["props"].get("description", "")
                        resource["props"]["savedDate"] = note.get("savedDate") or resource["props"].get("savedDate", today)
                if person_id is not None:
                    if add_rel_unique(person_id, "CREATED", resource["id"], {}):
                        stats["created_links"] += 1
            category_counts["keep"] = stats

        if "saved" in selected:
            stats = {"resources": 0, "bookmarked_links": 0, "negatives": 0}
            for link in payload.get("saved", {}).get("links", []):
                url = link.get("url") or ""
                if not url:
                    continue
                if existing_resource_by_url(url) is not None:
                    duplicates_skipped += 1
                    continue
                date_text = link.get("date") or today
                resource = add_node(("Resource",), {
                    "name": link.get("title") or url,
                    "url": url,
                    "type": link.get("type") or "bookmark",
                    "description": link.get("description") or "",
                    "savedDate": date_text,
                })
                stats["resources"] += 1
                if person_id is not None:
                    props = {"kind": "bookmarked", "date": date_text, "dateTime": f"{date_text}T00:00:00"}
                    if add_rel_unique(person_id, "INTERACTION", resource["id"], props):
                        stats["bookmarked_links"] += 1
            negatives = payload.get("saved", {}).get("negatives", [])
            if negatives:
                try:
                    save_settings(SETTINGS_FILE, {"negative_preferences": negatives})
                    stats["negatives"] = len(negatives)
                except OSError as error:
                    warnings.append(f"could not save negative preferences: {error}")
            category_counts["saved"] = stats

        if "books" in selected:
            stats = {"books": 0}
            for book in payload.get("books", []):
                url = book.get("url") or ""
                if existing_resource_by_url(url) is not None:
                    duplicates_skipped += 1
                    continue
                add_node(("Resource",), {
                    "name": book.get("title") or "Untitled book",
                    "url": url,
                    "type": "book",
                    "description": book.get("description") or "Google Play Book imported from Google Takeout",
                    "savedDate": today,
                })
                stats["books"] += 1
            category_counts["books"] = stats

        if "youtube" in selected_phase2:
            stats = {
                "channels": 0, "videos": 0, "follows": 0, "interactions": 0,
                "channel_links": 0,
                "excluded_ads": int(phase2.get("youtube", {}).get("excluded_ads") or 0),
            }
            youtube = phase2.get("youtube", {})
            for channel in youtube.get("channels", []):
                url = channel.get("url") or ""
                channel_name = str(channel.get("name") or "").strip()
                existing_channel = (
                    existing_channels_by_url.get(norm_url(url))
                    or existing_channels_by_name.get(channel_name.lower())
                )
                if existing_channel is not None:
                    duplicates_skipped += 1
                    continue
                channel_node = add_node(("Resource",), {
                    "name": channel_name or "YouTube channel",
                    "url": url,
                    "type": "channel",
                    "description": channel.get("description") or "",
                })
                stats["channels"] += 1
                if person_id is not None:
                    rel_props = {
                        "watchCount": int(channel.get("watches") or 0),
                        "likedCount": int(channel.get("likes") or 0),
                    }
                    if channel.get("last_date"):
                        rel_props["lastWatched"] = channel["last_date"]
                    if add_rel_unique(person_id, "FOLLOWS", channel_node["id"], rel_props):
                        stats["follows"] += 1
            def channel_node_for(channel_id, channel_name):
                node = None
                if channel_id:
                    channel_url = (
                        f"https://www.youtube.com/channel/{channel_id}"
                        if not channel_id.startswith("@")
                        else f"https://www.youtube.com/{channel_id}"
                    )
                    node = existing_channels_by_url.get(norm_url(channel_url))
                if node is None and channel_name:
                    node = existing_channels_by_name.get(channel_name.lower())
                return node

            for video in youtube.get("videos", []):
                url = video.get("url") or ""
                channel_id = str(video.get("channel_id") or "").strip()
                channel_name = str(video.get("channel_name") or "").strip()
                watches = int(video.get("watches") or 0)
                watch_days = int(video.get("watch_days") or 0)
                existing_video = existing_resource_by_url(url) if url else None
                if not url or existing_video is not None:
                    if existing_video is not None:
                        # Re-import enriches an existing video with new metadata without duplicating it.
                        props = existing_video["props"]
                        if channel_name and not props.get("channel"):
                            props["channel"] = channel_name
                        if watches > 0 and not props.get("watchCount"):
                            props["watchCount"] = watches
                        if watch_days > 0 and not props.get("watchDays"):
                            props["watchDays"] = watch_days
                        channel_node = channel_node_for(channel_id, channel_name)
                        if channel_node is not None and add_rel_unique(
                            channel_node["id"], "PUBLISHED_BY", existing_video["id"], {}
                        ):
                            stats["channel_links"] += 1
                    duplicates_skipped += 1
                    continue
                video_props = {
                    "name": video.get("title") or "YouTube video",
                    "url": url,
                    "type": "youTubeVideo",
                    "description": (
                        f"YouTube video by {channel_name or 'unknown channel'} "
                        "imported from Google Takeout"
                    ),
                }
                if channel_name:
                    video_props["channel"] = channel_name
                if watches > 0:
                    video_props["watchCount"] = watches
                if watch_days > 0:
                    video_props["watchDays"] = watch_days
                if video.get("first_date"):
                    video_props["savedDate"] = video["first_date"]
                if video.get("last_date"):
                    video_props["lastVisited"] = video["last_date"]
                video_node = add_node(("Resource",), video_props)
                stats["videos"] += 1
                channel_node = channel_node_for(channel_id, channel_name)
                if channel_node is not None and add_rel_unique(
                    channel_node["id"], "PUBLISHED_BY", video_node["id"], {}
                ):
                    stats["channel_links"] += 1
                if person_id is not None:
                    if watches > 0:
                        interaction_props = {"kind": "watched"}
                        if video.get("last_watch_date"):
                            interaction_props["date"] = video["last_watch_date"]
                        if video.get("last_watch_datetime"):
                            interaction_props["dateTime"] = video["last_watch_datetime"]
                        if add_rel_unique(person_id, "INTERACTION", video_node["id"], interaction_props):
                            stats["interactions"] += 1
                    if int(video.get("likes") or 0) > 0:
                        interaction_props = {"kind": "liked"}
                        if video.get("last_like_date"):
                            interaction_props["date"] = video["last_like_date"]
                        if video.get("last_like_datetime"):
                            interaction_props["dateTime"] = video["last_like_datetime"]
                        if add_rel_unique(person_id, "INTERACTION", video_node["id"], interaction_props):
                            stats["interactions"] += 1
            category_counts["youtube"] = stats

        if "news" in selected_phase2:
            stats = {"resources": 0, "topics": 0, "about_links": 0}
            news_topic = next(
                (
                    n for n in self.nodes
                    if "Topic" in n["labels"] and str(n["props"].get("name") or "").strip().lower() == "news"
                ),
                None,
            )
            if news_topic is None:
                news_topic = add_node(("Topic",), {
                    "name": "News",
                    "description": "News stories read in Google News (Google Takeout), linked with Resource -[ABOUT]-> Topic.",
                    "keywords": ["news"],
                })
                stats["topics"] += 1
            else:
                duplicates_skipped += 1
            for article in phase2.get("news", {}).get("articles", []):
                url = article.get("url") or ""
                if not url or existing_resource_by_url(url) is not None:
                    duplicates_skipped += 1
                    continue
                resource_props = {
                    "name": article.get("title") or url,
                    "url": url,
                    "type": "article",
                    "description": (
                        f"Google News story from {article.get('domain') or 'news source'} "
                        f"(read {int(article.get('reads') or 1)} time(s))"
                    ),
                }
                if article.get("first_date"):
                    resource_props["savedDate"] = article["first_date"]
                if article.get("last_date"):
                    resource_props["lastVisited"] = article["last_date"]
                resource = add_node(("Resource",), resource_props)
                stats["resources"] += 1
                if add_rel_unique(resource["id"], "ABOUT", news_topic["id"], {"strength": 100.0}):
                    stats["about_links"] += 1
            category_counts["news"] = stats

        if "search" in selected_phase3:
            stats = {"queries": 0}
            existing_query_names = resource_names_by_type.setdefault("searchQuery", set())
            existing_query_urls = resource_urls_by_type.setdefault("searchQuery", set())
            for record in phase3.get("search", {}).get("queries", []):
                query = str(record.get("query") or "").strip()
                url = str(record.get("url") or "").strip()
                key = norm_url(url)
                if not query or not url:
                    continue
                if query.lower() in existing_query_names or key in existing_query_urls:
                    duplicates_skipped += 1
                    continue
                count = int(record.get("count") or 1)
                description = f"Google Search query (searched {count} time(s)"
                first_text = record.get("first_datetime") or record.get("first_date") or ""
                last_text = record.get("last_datetime") or record.get("last_date") or ""
                if first_text:
                    description += f"; first {first_text}"
                if last_text:
                    description += f"; last {last_text}"
                description += ")"
                props = {
                    "name": query,
                    "url": url,
                    "type": "searchQuery",
                    "description": description,
                }
                if record.get("first_date"):
                    props["savedDate"] = record["first_date"]
                if record.get("last_date"):
                    props["lastVisited"] = record["last_date"]
                add_node(("Resource",), props)
                stats["queries"] += 1
            category_counts["search"] = stats

        if "chrome" in selected_phase3:
            stats = {"bookmarks": 0, "history_urls": 0, "visits": 0, "interactions": 0}
            existing_bookmark_urls = resource_urls_by_type.setdefault("bookmark", set())
            existing_history_urls = resource_urls_by_type.setdefault("browserHistory", set())
            for bookmark in phase3.get("chrome", {}).get("bookmarks", []):
                url = str(bookmark.get("url") or "").strip()
                key = norm_url(url)
                if not url or not key:
                    duplicates_skipped += 1
                    continue
                if key in existing_bookmark_urls:
                    existing_bookmark = existing_resource_by_url(url)
                    folder = str(bookmark.get("folder") or "").strip()
                    if existing_bookmark is not None and folder and not existing_bookmark["props"].get("folder"):
                        existing_bookmark["props"]["folder"] = folder
                    duplicates_skipped += 1
                    continue
                bookmark_props = {
                    "name": bookmark.get("title") or url,
                    "url": url,
                    "type": "bookmark",
                    "savedDate": today,
                }
                if bookmark.get("folder"):
                    bookmark_props["folder"] = bookmark["folder"]
                bookmark_node = add_node(("Resource",), bookmark_props)
                stats["bookmarks"] += 1
                if person_id is not None:
                    rel_props = {"kind": "bookmarked"}
                    if bookmark.get("date"):
                        rel_props["date"] = bookmark["date"]
                    if bookmark.get("dateTime"):
                        rel_props["dateTime"] = bookmark["dateTime"]
                    if add_rel_unique(person_id, "INTERACTION", bookmark_node["id"], rel_props):
                        stats["interactions"] += 1
            for record in phase3.get("chrome", {}).get("history", []):
                url = str(record.get("url") or "").strip()
                key = norm_url(url)
                if not url or not key:
                    duplicates_skipped += 1
                    continue
                if key in existing_history_urls:
                    existing_history = existing_resource_by_url(url)
                    context = str(record.get("search_context") or "").strip()
                    if existing_history is not None and context and not existing_history["props"].get("searchContext"):
                        existing_history["props"]["searchContext"] = context
                    duplicates_skipped += 1
                    continue
                props = {
                    "name": record.get("title") or url,
                    "url": url,
                    "type": "browserHistory",
                }
                if record.get("last_date"):
                    props["lastVisited"] = record["last_date"]
                if record.get("search_context"):
                    props["searchContext"] = record["search_context"]
                history_node = add_node(("Resource",), props)
                stats["history_urls"] += 1
                occurrences = record.get("occurrences") or []
                stats["visits"] += len(occurrences)
                if person_id is not None:
                    for occurrence in occurrences:
                        rel_props = {"kind": "visit"}
                        if occurrence.get("date"):
                            rel_props["date"] = occurrence["date"]
                        if occurrence.get("dateTime"):
                            rel_props["dateTime"] = occurrence["dateTime"]
                        self.relationships.append({
                            "source": person_id,
                            "type": "INTERACTION",
                            "target": history_node["id"],
                            "props": rel_props,
                        })
                        new_relationships += 1
                        stats["interactions"] += 1
            category_counts["chrome"] = stats

        if "maps" in selected_phase4:
            stats = {"places": 0, "saved_links": 0}
            pre_existing_place_names = set(existing_places_by_name)
            for place in phase4.get("maps", {}).get("places", []):
                name = str(place.get("name") or "").strip()
                if not name:
                    continue
                if name.lower() in pre_existing_place_names:
                    duplicates_skipped += 1
                    continue
                props = {"name": name}
                address = str(place.get("address") or "").strip()
                category = str(place.get("category") or "").strip()
                url = str(place.get("url") or "").strip()
                if address:
                    props["address"] = address
                if category:
                    props["category"] = category
                if url:
                    props["url"] = url
                place_node = add_node(("Place",), props)
                stats["places"] += 1
                if person_id is not None and add_rel_unique(person_id, "SAVED", place_node["id"], {}):
                    stats["saved_links"] += 1
            category_counts["maps"] = stats

        self.mark_new_items_visible(node_ids_before, rel_ids_before)
        had_form_values = self.editing is not None or bool(self.entries)
        if had_form_values:
            self.cancel_editing()
        elif ontology_updated:
            self.build_form()
        self.refresh_tree()
        if getattr(self, "quick_active", None) is not None:
            self.refresh_quick_suggestions(preserve=False)
        detail_parts = []
        if "notebooklm" in selected:
            st = category_counts.get("notebooklm", {})
            detail_parts.append(
                f"NotebookLM: {st.get('notebooks', 0)} notebooks, {st.get('sources', 0)} sources, "
                f"{st.get('artifacts', 0)} artifacts, {st.get('questions', 0)} questions, "
                f"{st.get('chat_responses', 0)} chat responses"
            )
        if "keep" in selected:
            st = category_counts.get("keep", {})
            detail_parts.append(f"Keep: {st.get('notes', 0)} notes")
        if "saved" in selected:
            st = category_counts.get("saved", {})
            detail_parts.append(
                f"Saved/Discover: {st.get('resources', 0)} resources, "
                f"{st.get('bookmarked_links', 0)} bookmarked links, {st.get('negatives', 0)} negative preferences"
            )
        if "books" in selected:
            detail_parts.append(f"Play Books: {category_counts.get('books', {}).get('books', 0)} books")
        if "youtube" in selected_phase2:
            st = category_counts.get("youtube", {})
            detail_parts.append(
                f"YouTube: {st.get('channels', 0)} channels, {st.get('videos', 0)} videos, "
                f"{st.get('follows', 0)} follows, {st.get('interactions', 0)} video interactions, "
                f"{st.get('channel_links', 0)} channel links, "
                f"{st.get('excluded_ads', 0)} ads excluded"
            )
        if "news" in selected_phase2:
            st = category_counts.get("news", {})
            detail_parts.append(
                f"News: {st.get('resources', 0)} stories, {st.get('topics', 0)} topic(s), "
                f"{st.get('about_links', 0)} ABOUT links"
            )
        if "search" in selected_phase3:
            st = category_counts.get("search", {})
            detail_parts.append(f"Search: {st.get('queries', 0)} query resources")
        if "chrome" in selected_phase3:
            st = category_counts.get("chrome", {})
            detail_parts.append(
                f"Chrome: {st.get('bookmarks', 0)} bookmarks, {st.get('history_urls', 0)} history URLs, "
                f"{st.get('visits', 0)} visits, {st.get('interactions', 0)} interactions"
            )
        if "maps" in selected_phase4:
            st = category_counts.get("maps", {})
            detail_parts.append(
                f"Maps: {st.get('places', 0)} places, {st.get('saved_links', 0)} SAVED links"
            )
        phases_present = sorted({
            takeout_import.CATEGORY_PHASES.get(key)
            for key in selected
            if takeout_import.CATEGORY_PHASES.get(key)
        })
        if len(phases_present) == 1:
            phase_label = f"Phase {phases_present[0]}"
        elif phases_present:
            phase_label = "Phases " + "-".join(str(phase) for phase in phases_present)
        else:
            phase_label = "Import"
        status = (
            f"Imported Google Takeout {phase_label}: {new_nodes} new nodes, {new_relationships} new relationships"
        )
        if duplicates_skipped:
            status += f", {duplicates_skipped} duplicates skipped"
        if detail_parts:
            status += " (" + "; ".join(detail_parts) + ")"
        if ontology_updated:
            status += "; approved ontology additions were added and saved"
        if skipped_later:
            status += "; skipped later-phase categories: " + ", ".join(
                takeout_import.CATEGORY_LABELS[key] for key in skipped_later
            )
        if person_id is None and any(key in selected for key in ("keep", "saved", "youtube", "chrome", "maps")):
            status += "; no Person node found, so Person relationships were skipped"
        if warnings:
            status += "; warnings: " + "; ".join(warnings)
        status += ". Use Save changes to database to keep them."
        self.status.set(status)
        if any(key in selected for key in ("youtube", "chrome")):
            self.mark_generation_data_changed()
        return {
            "nodes_created": new_nodes,
            "relationships_created": new_relationships,
            "duplicates_skipped": duplicates_skipped,
            "categories": category_counts,
            "ontology_updated": ontology_updated,
            "negatives_saved": category_counts.get("saved", {}).get("negatives", 0),
            "skipped_categories": skipped_later,
            "warnings": warnings,
            "status": status,
        }

    def project_choices_for_import(self):
        """Project nodes for the import dialog dropdown, reading the database if the tab is empty."""
        projects = [n for n in self.nodes if "Project" in n["labels"]]
        db_file = self.database_file()
        if not projects and not self.nodes and db_file.exists():
            try:
                db_nodes, _ = load_graph(db_file, self.ontology())
                projects = [n for n in db_nodes if "Project" in n["labels"]]
            except (ValueError, sqlite3.Error, OSError):
                pass
        return projects

    def ask_note_sources(self):
        """Ask for note files or a folder to import. Return (paths, recursive, project_id) or None.

        project_id is set only when the user opts into HAS links to a chosen Project.
        """
        dialog = tk.Toplevel(self)
        dialog.title("Import local notes")
        dialog.transient(self.winfo_toplevel())
        chosen = {"selection": None}
        recursive = tk.BooleanVar(value=True)
        link_has = tk.BooleanVar(value=False)
        project_var = tk.StringVar(value="")

        projects = self.project_choices_for_import()
        display_to_id = {}
        project_values = []
        for node in projects:
            name = str(node["props"].get("name") or node["id"])
            display = f"{node['id']}: {name}"
            display_to_id[display] = node["id"]
            project_values.append(display)
        if project_values:
            project_var.set(project_values[0])

        ttk.Label(
            dialog,
            text="Import local .txt, .md, .docx and .pdf files as Resources with type='notes'.\n"
            "Choose individual files or a whole folder to scan. Notes get savedDate = today's upload\n"
            "date (kept on re-import) and a last-modified INTERACTION from a Person node.",
            wraplength=480,
            justify="left",
        ).grid(row=0, column=0, columnspan=3, sticky="w", padx=10, pady=(10, 4))
        ttk.Checkbutton(
            dialog, text="Include subfolders (when choosing a folder)", variable=recursive
        ).grid(row=1, column=0, columnspan=3, sticky="w", padx=10, pady=2)

        link_check = ttk.Checkbutton(
            dialog, text="Add HAS relationships from a Project to the imported notes", variable=link_has
        )
        link_check.grid(row=2, column=0, columnspan=3, sticky="w", padx=10, pady=2)

        picker_frame = ttk.Frame(dialog)
        picker_frame.grid(row=3, column=0, columnspan=3, sticky="w", padx=24, pady=(0, 4))
        ttk.Label(picker_frame, text="Project:").pack(side="left")
        project_box = ttk.Combobox(
            picker_frame,
            state="readonly",
            values=project_values,
            textvariable=project_var,
            width=42,
        )
        project_box.pack(side="left", padx=(6, 0))

        def sync_link_state():
            enabled = link_has.get() and bool(projects)
            project_box.configure(state="readonly" if enabled else "disabled")

        if not projects:
            link_check.configure(state="disabled")
            project_var.set("")
        sync_link_state()
        link_check.configure(command=sync_link_state)

        filetypes = [
            ("Note files", "*.txt *.md *.docx *.pdf"),
            ("Text files", "*.txt"),
            ("Markdown files", "*.md"),
            ("Word documents", "*.docx"),
            ("PDF files", "*.pdf"),
            ("All files", "*.*"),
        ]

        def finish(selection):
            chosen["selection"] = selection
            dialog.destroy()

        def selected_project_id():
            if not link_has.get():
                return None
            project_id = display_to_id.get(project_var.get())
            if project_id is None:
                messagebox.showwarning(
                    "Import notes",
                    "Choose a Project for the HAS relationships, or untick the HAS option.",
                    parent=dialog,
                )
            return project_id

        def choose_files():
            project_id = selected_project_id()
            if link_has.get() and project_id is None:
                return
            paths = filedialog.askopenfilenames(
                parent=dialog, title="Select note files", filetypes=filetypes
            )
            if paths:
                finish((list(paths), recursive.get(), project_id))

        def choose_folder():
            project_id = selected_project_id()
            if link_has.get() and project_id is None:
                return
            folder = filedialog.askdirectory(parent=dialog, title="Select folder containing notes")
            if folder:
                finish(([folder], recursive.get(), project_id))

        buttons = ttk.Frame(dialog)
        buttons.grid(row=4, column=0, columnspan=3, sticky="w", padx=10, pady=10)
        ttk.Button(buttons, text="Choose files...", command=choose_files).pack(side="left")
        ttk.Button(buttons, text="Choose folder...", command=choose_folder).pack(side="left", padx=6)
        ttk.Button(buttons, text="Cancel", command=lambda: finish(None)).pack(side="left")

        dialog.protocol("WM_DELETE_WINDOW", lambda: finish(None))
        try:
            dialog.grab_set()
        except tk.TclError:
            pass
        self.wait_window(dialog)
        return chosen["selection"]

    def note_relationship_status(self, info, person_id):
        if person_id is None:
            mod_text = " No Person node found, so last-modified INTERACTIONs were skipped."
        else:
            mod_text = (
                f" Last-modified INTERACTIONs: {info['mod_added']} created, "
                f"{info['mod_updated']} updated."
            )
        return mod_text

    def import_notes(self, paths, recursive=True, project_id=None):
        files = collect_note_files(paths, recursive=recursive)
        if not files:
            self.status.set("No .txt, .md, .docx or .pdf files found in the selection.")
            messagebox.showinfo("Import notes", self.status.get())
            return
        db_file = self.database_file()
        loaded_db = False
        if not self.nodes and not self.relationships and db_file.exists():
            try:
                self.read_database()
            except (ValueError, sqlite3.Error, OSError) as error:
                self.status.set(f"Not imported: could not load {db_file.name} first ({error})")
                return
            loaded_db = True
        if project_id is not None:
            project_node = self.node_by_id(project_id)
            if project_node is None or "Project" not in project_node["labels"]:
                raise ValueError(f"Project node '{project_id}' was not found in the Data tab")
        person_id = self.automatic_person_id()
        node_ids_before, rel_ids_before = self.visible_snapshot()
        new, updated, unchanged, self.next_id, errors, info = merge_note_files(
            self.nodes,
            files,
            self.next_id,
            self.ontology(),
            relationships=self.relationships,
            person_id=person_id,
            project_ids=[project_id] if project_id else None,
        )
        self.mark_new_items_visible(node_ids_before, rel_ids_before)
        if self.editing is not None or self.entries:
            self.cancel_editing()
        self.refresh_tree()
        prefix = self.loaded_database_prefix(db_file, loaded_db)
        file_word = "file" if len(files) == 1 else "files"
        error_word = "file" if len(errors) == 1 else "files"
        error_note = (
            f" {len(errors)} {error_word} had no readable text (imported metadata only)." if errors else ""
        )
        has_note = f" Added {info['has_added']} HAS relationship(s) to the Project." if project_id else ""
        self.status.set(
            f"{prefix}Imported {len(files)} note {file_word}: {new} new resources, {updated} updated, "
            f"{unchanged} unchanged (type='notes').{self.note_relationship_status(info, person_id)}"
            f"{has_note}{error_note} Use Save changes to database to keep them."
        )
        if errors:
            shown = "\n".join(f"- {name}: {reason}" for name, reason in errors[:15])
            if len(errors) > 15:
                shown += f"\n... and {len(errors) - 15} more"
            messagebox.showwarning(
                "Import notes",
                "These files were imported with their file details, but their text could not be read:\n\n" + shown,
            )

    def import_project_folder_notes(self, folder, project_id=None):
        """Auto-import note files from a Project's folder and link them with HAS when the Project is added."""
        folder_text = str(folder).strip().strip('"')
        folder_path = Path(folder_text).expanduser()
        if not folder_path.is_dir():
            self.status.set(f"{self.status.get()} Folder '{folder}' was not found, so no notes were imported.")
            messagebox.showwarning(
                "Project folder",
                f"Folder '{folder}' does not exist or is not a folder.\n\n"
                "The Project node was added, but no notes were imported.",
            )
            return
        try:
            files = collect_note_files([folder_path], recursive=True)
        except OSError as error:
            self.status.set(f"{self.status.get()} Could not scan folder '{folder}': {error}")
            messagebox.showerror("Import notes", f"Could not scan folder '{folder}': {error}")
            return
        if not files:
            self.status.set(f"{self.status.get()} No note files found in folder '{folder}'.")
            messagebox.showinfo(
                "Project folder",
                f"No .txt, .md, .docx or .pdf files were found in\n{folder_path}\n\n"
                "The Project node was added.",
            )
            return
        person_id = self.automatic_person_id()
        node_ids_before, rel_ids_before = self.visible_snapshot()
        try:
            new, updated, unchanged, self.next_id, errors, info = merge_note_files(
                self.nodes,
                files,
                self.next_id,
                self.ontology(),
                relationships=self.relationships,
                person_id=person_id,
                project_ids=[project_id] if project_id else None,
            )
        except (OSError, ValueError) as error:
            messagebox.showerror("Import notes", f"Could not import notes from '{folder}': {error}")
            return
        self.mark_new_items_visible(node_ids_before, rel_ids_before)
        self.refresh_tree()
        file_word = "file" if len(files) == 1 else "files"
        summary = (
            f"{self.status.get()} Auto-imported {len(files)} note {file_word} from its folder "
            f"(including subfolders): {new} new resources, {updated} updated, {unchanged} unchanged (type='notes')."
            f"{self.note_relationship_status(info, person_id)}"
            f" Added {info['has_added']} HAS relationship(s) from this Project."
        )
        if errors:
            summary += f" {len(errors)} had no readable text."
        summary += " Use Save changes to database to keep them."
        self.status.set(summary)
        if errors:
            shown = "\n".join(f"- {name}: {reason}" for name, reason in errors[:15])
            if len(errors) > 15:
                shown += f"\n... and {len(errors) - 15} more"
            messagebox.showwarning(
                "Import notes",
                "Some files from the project folder were imported with their file details, but their text could not be read:\n\n"
                + shown,
            )

    def import_history(self, path):
        visits_by_name, occurrences = parse_history_csv(path)
        db_file = self.database_file()
        loaded_db = False
        if not self.nodes and not self.relationships and db_file.exists():
            try:
                self.read_database()
            except (ValueError, sqlite3.Error, OSError) as error:
                self.status.set(f"Not imported: could not load {db_file.name} first ({error})")
                return
            loaded_db = True
        person_id = self.automatic_person_id()
        node_ids_before, rel_ids_before = self.visible_snapshot()
        new, updated, interactions, self.next_id = merge_history_visits(
            self.nodes, self.relationships, visits_by_name, occurrences, self.next_id, person_id
        )
        self.mark_new_items_visible(node_ids_before, rel_ids_before)
        if self.editing is not None or self.entries:
            self.cancel_editing()
        self.refresh_tree()
        prefix = self.loaded_database_prefix(db_file, loaded_db)
        person_note = "" if person_id is not None else " No Person node found, so no INTERACTION relationships were created."
        self.status.set(
            f"{prefix}Imported {len(occurrences)} visits ({len(visits_by_name)} unique resource names): "
            f"{new} new resources, {updated} updated, {interactions} INTERACTION relationships created.{person_note} "
            "Use Save changes to database to keep them."
        )
        self.mark_generation_data_changed()

    def save_to_database(self):
        db_file = self.database_file()
        try:
            self.validate_data()
            db_file.parent.mkdir(parents=True, exist_ok=True)
            save_graph(db_file, self.nodes, self.relationships, self.ontology())
        except (ValueError, sqlite3.Error, OSError) as error:
            self.status.set(f"Not saved: {error}")
            return
        self.saved_data = copy.deepcopy((self.nodes, self.relationships))
        self._load_migration_note = ""
        if hasattr(self.app, "set_active_database"):
            self.app.set_active_database(db_file)
        self.status.set(f"Saved {len(self.nodes)} nodes and {len(self.relationships)} relationships to {db_file.name}")

    def loaded_database_prefix(self, db_file, loaded_db):
        if not loaded_db:
            return ""
        prefix = f"Loaded {db_file.name} into the empty Data tab first. "
        note = getattr(self, "_load_migration_note", "")
        if note:
            prefix += note + " "
        return prefix

    def read_database(self, path=None):
        self.ensure_account_import_ontology_file()
        db_file = Path(path) if path is not None else self.database_file()
        self.nodes, self.relationships = load_graph(db_file, self.ontology())
        self.next_id = max((int(node["id"][1:]) for node in self.nodes), default=0) + 1
        self.saved_data = copy.deepcopy((self.nodes, self.relationships))
        migrated = self.migrate_account_import_nodes(refresh=False, announce=False)
        self._load_migration_note = account_migration_text(migrated)
        self.expanded_node_ids.clear()
        self.shown_node_ids.clear()
        self.extra_shown_relationships.clear()
        self._extra_shown_rel_ids.clear()

    def load_from_database(self):
        db_file = self.database_file()
        if not db_file.exists():
            self.status.set(f"{db_file.name} does not exist yet")
            return
        node_count = len(self.nodes)
        rel_count = len(self.relationships)
        messagebox.showwarning(
            "Load full database",
            "Loading the full database displays every node and relationship at once. "
            f"This database has {node_count} nodes and {rel_count} relationships; loading them all "
            "can take several seconds and make the window temporarily unresponsive.",
        )
        if not messagebox.askyesno(
            "Load full database",
            f"Load all {node_count} nodes and {rel_count} relationships from {db_file.name}?\n"
            "Unsaved Data tab changes will be replaced.",
        ):
            self.status.set("Load full database cancelled.")
            return
        try:
            self.read_database()
        except (ValueError, sqlite3.Error, OSError) as error:
            self.status.set(f"Not loaded: {error}")
            return
        self.set_lazy_view(False)
        self.cancel_editing()
        self.refresh_tree()
        note = getattr(self, "_load_migration_note", "")
        self.status.set(
            f"Loaded full database: {len(self.nodes)} nodes and {len(self.relationships)} relationships from {db_file.name}"
            + (f" {note}" if note else "")
        )

    def start_generation(self, scheduled=False):
        """Run topic/genre generation off the Tk thread.

        Manual runs open the preview. A scheduled run auto-applies high-confidence
        suggestions and opens a preview for whatever remains borderline.
        """
        if self.generation_running:
            return
        self.generation_running = True
        self._generation_scheduled = bool(scheduled)
        self.generate_button.configure(state="disabled")
        self.generation_status.set("Scheduled generation starting..." if scheduled else "Starting generation...")
        self.status.set("Scheduled generation running..." if scheduled else "Generating topics and genres...")
        nodes_snapshot = copy.deepcopy(self.nodes)
        relationships_snapshot = copy.deepcopy(self.relationships)
        ontology = self.ontology()
        settings = load_settings(SETTINGS_FILE)
        cache_path = self.database_file()
        messages = queue.Queue()
        self._generation_queue = messages

        def worker():
            try:
                messages.put(("progress", "Loading local embedding model (the first run downloads it)..."))
                embedder = generate_topics.LocalEmbedder()
                cache = generate_topics.EmbeddingCache(cache_path, embedder.name)
                proposal = generate_topics.propose(
                    nodes_snapshot,
                    relationships_snapshot,
                    ontology,
                    settings,
                    embedder,
                    cache,
                    progress=lambda text: messages.put(("progress", text)),
                )
                cache.flush()
                messages.put(("done", proposal))
            except generate_topics.GenerationError as error:
                messages.put(("error", str(error)))
            except Exception as error:  # keep the UI usable even on an unexpected failure
                messages.put(("error", f"Generation failed: {error}"))

        threading.Thread(target=worker, daemon=True).start()
        self.after(100, self._poll_generation)

    def _poll_generation(self):
        messages = self._generation_queue
        if messages is None:
            return
        try:
            while True:
                kind, payload = messages.get_nowait()
                if kind == "progress":
                    self.generation_status.set(payload)
                    self.status.set(payload)
                elif kind == "done":
                    self._generation_queue = None
                    self.generation_running = False
                    self.generate_button.configure(state="normal")
                    scheduled = getattr(self, "_generation_scheduled", False)
                    self._generation_scheduled = False
                    if scheduled:
                        self._finish_scheduled_generation(payload)
                    else:
                        self.generation_status.set("Preview opened")
                        self.status.set("Generation preview opened; nothing has been added to the Data tab yet.")
                        self.generation_dialog = GenerationPreviewDialog(self, payload)
                    return
                elif kind == "error":
                    self._generation_queue = None
                    self.generation_running = False
                    self.generate_button.configure(state="normal")
                    scheduled = getattr(self, "_generation_scheduled", False)
                    self._generation_scheduled = False
                    if scheduled:
                        self.generation_status.set("Scheduled generation skipped")
                        self.status.set(f"Scheduled generation skipped: {payload}")
                        self._record_schedule_result(False, payload)
                    else:
                        self.generation_status.set("Not generated")
                        self.status.set(f"Not generated: {payload}")
                        messagebox.showerror("Generate topics and genres", payload, parent=self)
                    return
        except queue.Empty:
            pass
        self.after(100, self._poll_generation)

    def _record_schedule_result(self, ok, error=""):
        now = datetime.now().isoformat(timespec="seconds")
        updates = {"generation_last_attempt": now}
        if ok:
            updates["generation_last_run"] = now
            updates["generation_pending_data"] = False
            updates["generation_last_error"] = ""
        else:
            updates["generation_last_error"] = str(error or "")[:300]
        try:
            save_settings(SETTINGS_FILE, updates)
        except OSError:
            pass
        if hasattr(self.app, "generation_state_changed"):
            self.app.generation_state_changed()

    def _finish_scheduled_generation(self, proposal):
        """Auto-apply high-confidence suggestions; leave the rest in a preview."""
        settings = load_settings(SETTINGS_FILE)
        auto_keys = generate_topics.auto_apply_keys(proposal, settings.get("generation_feedback"))
        pending = proposal
        auto_applied = 0
        auto_saved = False
        if auto_keys:
            auto_proposal = copy.deepcopy(proposal)
            pending = copy.deepcopy(proposal)
            for entry in list(proposal.suggestions):
                if entry["key"] in auto_keys:
                    generate_topics.remove_suggestion(pending, entry["key"])
                else:
                    generate_topics.remove_suggestion(auto_proposal, entry["key"])
            if not auto_proposal.is_empty():
                was_clean = not self.has_unsaved_changes()
                node_ids_before, rel_ids_before = self.visible_snapshot()
                self.next_id = generate_topics.apply_proposal(
                    self.nodes, self.relationships, self.next_id, auto_proposal
                )
                self.mark_new_items_visible(node_ids_before, rel_ids_before)
                self.refresh_tree()
                auto_applied = len(auto_keys)
                auto_keys_list = list(auto_keys)
                record_generation_feedback(proposal, auto_keys_list, "shown")
                record_generation_feedback(proposal, auto_keys_list, "applied")
                if was_clean:
                    self.save_to_database()
                    auto_saved = not self.has_unsaved_changes()
        self._record_schedule_result(True)
        saved_note = " and saved to database" if auto_saved else ""
        if not pending.is_empty():
            self.generation_status.set("Scheduled preview opened")
            self.status.set(
                f"Scheduled generation: auto-applied {auto_applied} high-confidence suggestion(s)"
                f"{saved_note}; remaining suggestions need review."
            )
            self.generation_dialog = GenerationPreviewDialog(self, pending)
        else:
            self.generation_status.set("Scheduled generation complete")
            self.status.set(
                f"Scheduled generation: auto-applied {auto_applied} high-confidence suggestion(s)"
                f"{saved_note}; nothing pending."
            )

    def mark_generation_data_changed(self):
        """Flag new imported data so a scheduled generation re-evaluates soon."""
        try:
            save_settings(SETTINGS_FILE, {"generation_pending_data": True})
        except OSError:
            pass
        if hasattr(self.app, "generation_state_changed"):
            self.app.generation_state_changed()


class SettingsTab(ttk.Frame):
    """Choose the owner (Person or App) and optionally assign/load databases per owner."""

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.status = tk.StringVar(value="")
        self.current_owner_text = tk.StringVar(value="")
        self.active_db_text = tk.StringVar(value="")
        self.existing_var = tk.StringVar(value="")
        self.owner_db_var = tk.StringVar(value="")
        self.load_db_var = tk.StringVar(value=str(getattr(app, "database_path", gui_default_db())))
        self.existing_map = {}
        self.existing_by_name = {}
        self.new_person_entries = {}
        self.schedule_var = tk.StringVar(value=getattr(app, "generation_schedule", DEFAULT_GENERATION_SCHEDULE))
        self.schedule_info = tk.StringVar(value="")
        self.rejected_summary = tk.StringVar(value="")
        self.rejected_keys = {}
        self.bridge_status = tk.StringVar(value="")
        self.bridge_code = tk.StringVar(value="")
        self.bridge_detail = tk.StringVar(value="")
        self.bridge_activity = tk.StringVar(value="")

        header = ttk.Frame(self)
        header.pack(fill="x", padx=12, pady=(8, 2))
        ttk.Label(header, text="Owner (primary user) and database", font=("Segoe UI", 11, "bold")).pack(anchor="w")
        ttk.Label(
            header,
            text="The owner Person is used for automatic import relationships and pre-selected in suggested relationships. "
            "If an owner has a database assigned below, switching to that owner also switches to their database.",
            wraplength=930,
            justify="left",
        ).pack(anchor="w", pady=(2, 4))
        owner_row = ttk.Frame(header)
        owner_row.pack(fill="x", pady=(2, 2))
        ttk.Label(owner_row, textvariable=self.current_owner_text, font=("Segoe UI", 10, "bold"), wraplength=650, justify="left").pack(side="left", fill="x", expand=True)
        self.set_app_button = ttk.Button(owner_row, text="Set owner to App (default)", command=self.set_app_owner)
        self.set_app_button.pack(side="left", padx=(8, 0))
        ttk.Label(header, textvariable=self.active_db_text, wraplength=930, justify="left").pack(anchor="w", pady=(2, 2))

        schedule_box = ttk.LabelFrame(self, text="Topic generation schedule", padding=6)
        schedule_box.pack(fill="x", padx=12, pady=4)
        ttk.Label(schedule_box, text="Run topic generation automatically:").pack(side="left")
        for value, label in (("daily", "Daily"), ("weekly", "Weekly"), ("monthly", "Monthly")):
            ttk.Radiobutton(
                schedule_box, text=label, value=value, variable=self.schedule_var,
                command=self.change_schedule,
            ).pack(side="left", padx=(8, 0))
        ttk.Label(
            schedule_box, textvariable=self.schedule_info, foreground="#555555"
        ).pack(side="left", padx=(12, 0))

        rejected_box = ttk.LabelFrame(
            self, text="Rejected topic and genre suggestions", padding=6,
        )
        rejected_box.pack(fill="x", padx=12, pady=4)
        ttk.Label(
            rejected_box, textvariable=self.rejected_summary, wraplength=930, justify="left",
        ).pack(anchor="w")
        rejected_tree_frame = ttk.Frame(rejected_box)
        rejected_tree_frame.pack(fill="x", pady=(4, 0))
        self.rejected_tree = ttk.Treeview(
            rejected_tree_frame, columns=("kind", "name", "key"),
            show="headings", height=3, selectmode="extended",
        )
        for column, title, width in (
            ("kind", "Kind", 110), ("name", "Suggestion", 330), ("key", "Stored identity", 330),
        ):
            self.rejected_tree.heading(column, text=title)
            self.rejected_tree.column(column, width=width, anchor="w")
        self.rejected_tree.pack(side="left", fill="x", expand=True)
        rejected_scroll = ttk.Scrollbar(
            rejected_tree_frame, orient="vertical", command=self.rejected_tree.yview,
        )
        rejected_scroll.pack(side="right", fill="y")
        self.rejected_tree.configure(yscrollcommand=rejected_scroll.set)
        rejected_buttons = ttk.Frame(rejected_box)
        rejected_buttons.pack(fill="x", pady=(4, 0))
        self.rejected_allow_button = ttk.Button(
            rejected_buttons, text="Allow selected again",
            command=self.allow_selected_rejected_suggestions,
        )
        self.rejected_allow_button.pack(side="left")
        self.rejected_clear_button = ttk.Button(
            rejected_buttons, text="Allow all again",
            command=self.allow_all_rejected_suggestions,
        )
        self.rejected_clear_button.pack(side="left", padx=(6, 0))

        bridge_box = ttk.LabelFrame(self, text="Account import connection (browser extension)", padding=6)
        bridge_box.pack(fill="x", padx=12, pady=4)
        ttk.Label(
            bridge_box, textvariable=self.bridge_status, wraplength=930, justify="left",
        ).pack(anchor="w")
        bridge_buttons = ttk.Frame(bridge_box)
        bridge_buttons.pack(fill="x", pady=(4, 0))
        self.bridge_pair_button = ttk.Button(
            bridge_buttons, text="Create pairing code", command=self.create_account_pairing_code,
        )
        self.bridge_pair_button.pack(side="left")
        self.bridge_unpair_button = ttk.Button(
            bridge_buttons, text="Revoke pairing", command=self.revoke_account_pairing,
        )
        self.bridge_unpair_button.pack(side="left", padx=(6, 0))
        self.bridge_file_button = ttk.Button(
            bridge_buttons, text="Import batch file...", command=self.import_account_batch_file,
        )
        self.bridge_file_button.pack(side="left", padx=(6, 0))
        ttk.Label(
            bridge_box, textvariable=self.bridge_code, foreground="#1a4d8f",
            font=("Segoe UI", 10, "bold"), wraplength=930, justify="left",
        ).pack(anchor="w", pady=(4, 0))
        ttk.Label(
            bridge_box, textvariable=self.bridge_detail, foreground="#555555",
            wraplength=930, justify="left",
        ).pack(anchor="w", pady=(2, 0))

        existing_box = ttk.LabelFrame(self, text="Set an existing Person as owner (primary user)", padding=6)
        existing_box.pack(fill="x", padx=12, pady=4)
        ttk.Label(existing_box, text="Existing Person:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.existing_combo = ttk.Combobox(
            existing_box, textvariable=self.existing_var, state="readonly", width=46
        )
        self.existing_combo.grid(row=0, column=1, sticky="w")
        self.set_existing_button = ttk.Button(existing_box, text="Set as owner", command=self.set_existing_owner)
        self.set_existing_button.grid(row=0, column=2, sticky="w", padx=(10, 4))
        ttk.Button(existing_box, text="Refresh list", command=self.refresh).grid(row=0, column=3, sticky="w")

        owner_db_box = ttk.LabelFrame(self, text="Database assigned to current owner", padding=6)
        owner_db_box.pack(fill="x", padx=12, pady=4)
        ttk.Label(owner_db_box, text="Database file:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.owner_db_entry = ttk.Entry(owner_db_box, textvariable=self.owner_db_var, width=44)
        self.owner_db_entry.grid(row=0, column=1, sticky="w")
        self.browse_owner_db_button = ttk.Button(owner_db_box, text="Browse...", command=self.browse_owner_database)
        self.browse_owner_db_button.grid(row=0, column=2, sticky="w", padx=(6, 4))
        self.assign_db_button = ttk.Button(owner_db_box, text="Assign to owner", command=self.assign_database_to_owner)
        self.assign_db_button.grid(row=0, column=3, sticky="w", padx=(4, 4))
        self.clear_owner_db_button = ttk.Button(owner_db_box, text="Clear assignment", command=self.clear_owner_database)
        self.clear_owner_db_button.grid(row=0, column=4, sticky="w", padx=(4, 0))
        ttk.Label(
            owner_db_box,
            text="Leave unassigned to keep the current database when switching to this owner.",
            wraplength=920,
        ).grid(row=1, column=0, columnspan=5, sticky="w", pady=(4, 0))

        load_db_box = ttk.LabelFrame(self, text="Load a database from Settings (optional — does not change owner or assignments)", padding=6)
        load_db_box.pack(fill="x", padx=12, pady=4)
        ttk.Label(load_db_box, text="Database file:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.load_db_entry = ttk.Entry(load_db_box, textvariable=self.load_db_var, width=44)
        self.load_db_entry.grid(row=0, column=1, sticky="w")
        self.browse_load_db_button = ttk.Button(load_db_box, text="Browse...", command=self.browse_load_database)
        self.browse_load_db_button.grid(row=0, column=2, sticky="w", padx=(6, 4))
        self.load_db_button = ttk.Button(load_db_box, text="Load database", command=self.load_database_from_settings)
        self.load_db_button.grid(row=0, column=3, sticky="w", padx=(6, 0))

        new_box = ttk.LabelFrame(self, text="Create a new Person and set them as owner at the same time", padding=6)
        new_box.pack(fill="x", padx=12, pady=4)
        self.new_person_frame = ttk.Frame(new_box)
        self.new_person_frame.pack(anchor="w", fill="x")
        self.person_props_signature = None
        self.new_person_entries = {}
        self.build_new_person_form()
        self.create_person_button = ttk.Button(
            new_box, text="Create Person and set as owner", command=self.create_person_owner
        )
        self.create_person_button.pack(anchor="w", pady=(6, 0))

        ttk.Label(self, textvariable=self.status, anchor="w", wraplength=930, justify="left").pack(fill="x", padx=12, pady=(4, 6))
        self.refresh()

    def build_new_person_form(self):
        try:
            person_props = self.app.ontology.node_type("Person").properties
        except KeyError:
            person_props = (PropertyDef("name", required=True),)
        self.person_props_signature = tuple((p.name, p.type, p.required) for p in person_props)
        for child in self.new_person_frame.winfo_children():
            child.destroy()
        self.new_person_entries = {}
        frame = self.new_person_frame
        for pair_index in range(0, len(person_props), 2):
            grid_row = pair_index // 2
            for offset, prop in enumerate(person_props[pair_index:pair_index + 2]):
                col = offset * 2
                label_text = prop.name + ("*" if prop.required else "")
                ttk.Label(frame, text=label_text).grid(row=grid_row, column=col, sticky="w", padx=(0 if offset == 0 else 16, 6), pady=2)
                variable = tk.StringVar(value="")
                if prop.choices:
                    widget = ttk.Combobox(frame, textvariable=variable, values=list(prop.choices), width=26)
                else:
                    widget = ttk.Entry(frame, textvariable=variable, width=28)
                widget.grid(row=grid_row, column=col + 1, sticky="w", pady=2)
                self.new_person_entries[prop.name] = (variable, prop)

    def persist_owner(self):
        try:
            save_owner(SETTINGS_FILE, self.app.owner)
            return ""
        except OSError as error:
            return f" (Warning: could not save settings file: {error})"

    def person_candidates(self):
        """Person nodes from the Data tab plus known databases (deduplicated by Person name)."""
        dt = self.app.data_tab
        candidates = [n for n in dt.nodes if "Person" in n["labels"]]
        seen_names = {str(n["props"].get("name") or "") for n in candidates}
        db_paths = []
        for value in list(getattr(self.app, "owner_databases", {}).values()) + [str(dt.database_file()), str(DATABASE_FILE)]:
            if value and value not in db_paths:
                db_paths.append(value)
        for value in db_paths:
            path = Path(value)
            if not path.exists():
                continue
            try:
                db_persons = load_persons(path, dt.ontology())
            except (ValueError, sqlite3.Error, OSError):
                continue
            for n in db_persons:
                pname = str(n["props"].get("name") or "")
                if pname and pname not in seen_names:
                    candidates.append(n)
                    seen_names.add(pname)
        return candidates

    def find_person_in_data_tab(self, name):
        return next(
            (n for n in self.app.data_tab.nodes if "Person" in n["labels"] and n["props"].get("name") == name),
            None,
        )

    def ensure_person_loaded(self, name):
        """Return the owner Person node in DataTab.nodes, reading the active database if DataTab is empty."""
        found = self.find_person_in_data_tab(name)
        dt = self.app.data_tab
        db_file = dt.database_file()
        if found is None and not dt.nodes and db_file.exists():
            if self.app.switch_database(db_file, confirm=True, allow_create=False):
                found = self.find_person_in_data_tab(name)
        return found

    def apply_owner_to_data_tab(self):
        dt = self.app.data_tab
        dt.refresh_suggestions()
        if getattr(dt, "quick_active", None) is not None:
            dt.refresh_quick_suggestions(preserve=True, prefer_owner=True)
        if dt.kind.get() == "relationship" and dt.editing is None:
            dt.on_rel_change()

    def switch_to_owner_database_if_set(self, target_owner):
        """Switch active database if target_owner has an assigned DB. Returns (ok, db_note)."""
        assigned = self.app.owner_database(target_owner)
        if assigned is None:
            return True, ""
        current = Path(self.app.database_path)
        dt = self.app.data_tab
        if assigned == current and dt.nodes:
            return True, f" Using their assigned database {assigned.name} (already active)."
        if not self.app.switch_database(assigned, confirm=True, allow_create=True):
            return False, ""
        if assigned.exists():
            return True, f" Switched database to {assigned.name}."
        return True, f" Set active database to {assigned.name} (not created yet — use Save changes to database to create it)."

    def set_existing_owner(self):
        chosen = self.existing_map.get(self.existing_var.get())
        if chosen is None:
            text = self.existing_var.get()
            short = text.split(": ", 1)[1].split(" (")[0] if ": " in text else text
            current_title = self.existing_by_name.get(short)
            if current_title is not None:
                chosen = self.existing_map[current_title]
        if chosen is None:
            self.status.set("Select an existing Person from the dropdown to set as owner.")
            return
        name = str(chosen["props"].get("name") or "").strip()
        new_owner = {"type": "person", "name": name}
        ok, db_note = self.switch_to_owner_database_if_set(new_owner)
        if not ok:
            self.status.set(f"Owner not changed to {name}: database switch was cancelled or failed.")
            self.app.data_tab.status.set(self.status.get())
            return

        self.app.owner = new_owner
        warn = self.persist_owner()
        node = self.find_person_in_data_tab(name)
        if node is None:
            node = self.ensure_person_loaded(name)
        self.apply_owner_to_data_tab()
        self.refresh()
        if node is not None:
            self.existing_var.set(self.app.data_tab.node_title(node))
            person_note = " Used for automatically created relationships and pre-selected in suggestions."
        else:
            db_name = Path(self.app.database_path).name
            person_note = f" Note: no Person named '{name}' is in {db_name}; automatic relationships use this Person once their node is loaded (or assign their database above)."
        if not db_note:
            db_note = f" Database kept as {Path(self.app.database_path).name}."
        msg = f"Set {name} as owner (primary user)." + db_note + person_note
        self.status.set(msg + warn)
        self.app.data_tab.status.set(msg)

    def set_app_owner(self):
        new_owner = {"type": "app"}
        ok, db_note = self.switch_to_owner_database_if_set(new_owner)
        if not ok:
            self.status.set("Owner not changed to App: database switch was cancelled or failed.")
            self.app.data_tab.status.set(self.status.get())
            return
        self.app.owner = new_owner
        warn = self.persist_owner()
        self.apply_owner_to_data_tab()
        self.refresh()
        if not db_note:
            db_note = f" Database kept as {Path(self.app.database_path).name}."
        msg = f"Owner set to App (default — automatic relationships use the first Person node in the graph).{db_note}"
        self.status.set(msg + warn)
        self.app.data_tab.status.set(f"Owner set to App (default).{db_note}")

    def browse_owner_database(self):
        path = filedialog.askopenfilename(
            title="Select database to assign to current owner",
            initialdir=str(Path(self.app.database_path).parent),
            filetypes=[("SQLite database", "*.db"), ("SQLite files", "*.sqlite *.sqlite3"), ("All files", "*.*")],
        )
        if path:
            self.owner_db_var.set(path)

    def browse_load_database(self):
        path = filedialog.askopenfilename(
            title="Select database to load",
            initialdir=str(Path(self.app.database_path).parent),
            filetypes=[("SQLite database", "*.db"), ("SQLite files", "*.sqlite *.sqlite3"), ("All files", "*.*")],
        )
        if path:
            self.load_db_var.set(path)

    def clean_db_path_text(self, text):
        text = text.strip()
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            text = text[1:-1].strip()
        return Path(text).expanduser().resolve() if text else None

    def assign_database_to_owner(self):
        path = self.clean_db_path_text(self.owner_db_var.get())
        if path is None:
            self.status.set("Enter or browse for a database file to assign to the current owner.")
            return
        if path.is_dir():
            self.status.set(f"Cannot assign {path}: it is a folder, not a database file.")
            return
        if path != Path(self.app.database_path):
            if not self.app.switch_database(path, confirm=True, allow_create=True):
                self.status.set(f"Database not assigned: switching to {path.name} was cancelled or failed.")
                return
        warn = self.app.assign_owner_database(self.app.owner, path)
        self.refresh()
        msg = (
            f"Assigned database {path} to owner {owner_label(self.app.owner)}. "
            "Switching to this owner will automatically switch to this database."
        )
        self.status.set(msg + warn)
        self.app.data_tab.status.set(msg)

    def clear_owner_database(self):
        had = self.app.owner_database(self.app.owner) is not None
        warn = self.app.clear_owner_database(self.app.owner)
        self.refresh()
        if had:
            msg = (
                f"Removed database assignment for owner {owner_label(self.app.owner)}. "
                "Switching to this owner will now keep the current database (or use Load database below)."
            )
        else:
            msg = f"Owner {owner_label(self.app.owner)} had no database assigned."
        self.status.set(msg + warn)
        self.app.data_tab.status.set(msg)

    def load_database_from_settings(self):
        path = self.clean_db_path_text(self.load_db_var.get())
        if path is None:
            self.status.set("Enter or browse for a database file to load.")
            return
        if not self.app.switch_database(path, confirm=True, allow_create=False):
            self.status.set(f"Database not loaded from {path}.")
            return
        dt = self.app.data_tab
        self.load_db_var.set(str(path))
        self.refresh()
        msg = (
            f"Loaded database {path} ({len(dt.nodes)} nodes, {len(dt.relationships)} relationships) from Settings. "
            f"Owner remains {owner_label(self.app.owner)}; owner database assignments are unchanged."
        )
        self.status.set(msg)
        dt.status.set(msg)

    def create_person_owner(self):
        dt = self.app.data_tab
        try:
            props = {}
            for name, (variable, prop) in self.new_person_entries.items():
                text = variable.get().strip()
                if not text:
                    if prop.required:
                        raise ValueError(f"'{name}' is required")
                    continue
                props[name] = parse_value(text, prop)
        except ValueError as error:
            self.status.set(f"Person not created: {error}")
            return

        existing_names = {
            str(n["props"].get("name") or "") for n in self.person_candidates()
        } | {
            str(n["props"].get("name") or "") for n in dt.nodes if "Person" in n["labels"]
        }
        if str(props["name"]) in existing_names:
            self.status.set(
                f"A Person named '{props['name']}' already exists. Select them under "
                "'Set an existing Person as owner' above instead."
            )
            return

        identifier = f"n{dt.next_id}"
        dt.next_id += 1
        node = {"id": identifier, "labels": ("Person",), "props": props}
        dt.nodes.append(node)
        if getattr(dt, "lazy_view", False):
            dt.shown_node_ids.add(identifier)
        self.app.owner = {"type": "person", "name": props["name"]}
        warn = self.persist_owner()

        dt.refresh_tree()
        self.apply_owner_to_data_tab()
        for variable, _prop in self.new_person_entries.values():
            variable.set("")
        self.refresh()
        self.existing_var.set(dt.node_title(node))
        db_file = dt.database_file()
        msg = (
            f"Created Person '{props['name']}' ({identifier}) and set as owner. "
            f"Use Save changes to database in the Data tab to keep this new Person in {db_file.name}. "
            "You can also assign a database to them above." + warn
        )
        self.status.set(msg)
        dt.status.set(msg)

    def change_schedule(self):
        value = normalize_generation_schedule(self.schedule_var.get())
        if hasattr(self.app, "set_generation_schedule"):
            self.app.set_generation_schedule(value)
        self.status.set(f"Topic generation schedule set to {value}.")
        self.refresh_schedule_info()

    def refresh_rejected_suggestions(self):
        """Show suggestions that future topic generation runs will skip."""
        tree = getattr(self, "rejected_tree", None)
        if tree is None:
            return
        entries = load_rejected_suggestions()
        tree.delete(*tree.get_children())
        self.rejected_keys = {}
        for index, entry in enumerate(entries):
            iid = f"rejected:{index}"
            kind = entry.get("kind") or "Suggestion"
            name = entry.get("name") or entry.get("key") or ""
            self.rejected_keys[iid] = entry["key"]
            tree.insert("", "end", iid=iid, values=(kind, name, entry["key"]))
        if entries:
            noun = "suggestion" if len(entries) == 1 else "suggestions"
            self.rejected_summary.set(
                f"{len(entries)} rejected {noun} stored in data/settings.json. Future generation "
                "runs skip them. Select entries and choose Allow selected again to restore them."
            )
        else:
            self.rejected_summary.set(
                "No topic, genre or related-topic suggestions have been rejected."
            )
        state = "normal" if entries else "disabled"
        self.rejected_allow_button.configure(state=state)
        self.rejected_clear_button.configure(state=state)

    def allow_selected_rejected_suggestions(self):
        tree = getattr(self, "rejected_tree", None)
        if tree is None:
            return
        keys = [self.rejected_keys.get(iid) for iid in tree.selection()]
        keys = [key for key in keys if key]
        if not keys:
            self.status.set("Select one or more rejected suggestions to allow again.")
            return
        try:
            removed = remove_rejected_suggestions(keys)
        except OSError as error:
            self.status.set(f"Could not update rejected suggestions: {error}")
            return
        self.refresh_rejected_suggestions()
        noun = "suggestion" if removed == 1 else "suggestions"
        self.status.set(f"Allowed {removed} rejected {noun} again for future generation runs.")

    def allow_all_rejected_suggestions(self):
        try:
            removed = clear_rejected_suggestions()
        except OSError as error:
            self.status.set(f"Could not update rejected suggestions: {error}")
            return
        self.refresh_rejected_suggestions()
        noun = "suggestion" if removed == 1 else "suggestions"
        self.status.set(f"Allowed all {removed} rejected {noun} again for future generation runs.")

    def refresh_schedule_info(self):
        settings = load_settings(SETTINGS_FILE)
        schedule = normalize_generation_schedule(
            settings.get("generation_schedule", getattr(self.app, "generation_schedule", DEFAULT_GENERATION_SCHEDULE))
        )
        self.schedule_var.set(schedule)
        due = generation_due_at(schedule, settings.get("generation_last_run"))
        if due is None:
            self.schedule_info.set("")
            return
        text = f"Next run: {due.strftime('%Y-%m-%d %H:%M')}"
        if settings.get("generation_pending_data"):
            text += " (new imported data waiting)"
        if settings.get("generation_last_error"):
            text += " (last attempt failed)"
        self.schedule_info.set(text)

    def refresh_active_database_label(self):
        self.active_db_text.set(f"Active database: {getattr(self.app, 'database_path', gui_default_db())}")

    def refresh_bridge_status(self, snapshot=None):
        """Show the loopback receiver, pairing code/status and waiting batches."""
        bridge = getattr(self.app, "account_bridge", None)
        if bridge is None:
            self.bridge_status.set("Account import receiver is not available.")
            self.bridge_code.set("")
            self.bridge_detail.set("")
            self.bridge_pair_button.configure(state="disabled")
            self.bridge_unpair_button.configure(state="disabled")
            self.bridge_file_button.configure(state="disabled")
            return
        snap = snapshot if snapshot is not None else bridge.snapshot()
        if snap.get("listening"):
            text = f"Receiver: {snap.get('baseUrl')} (this computer only). "
            if snap.get("paired"):
                text += f"Paired with {snap.get('client') or 'a browser extension'}."
            else:
                text += "Not paired."
        else:
            text = "Receiver not running"
            text += f": {snap['error']}" if snap.get("error") else "."
        if snap.get("warning"):
            text += " " + snap["warning"]
        self.bridge_status.set(text)

        if snap.get("pairingCode"):
            line = f"Pairing code: {snap['pairingCode']}  (single use)"
            expires = snap.get("pairingExpiresAt")
            if expires:
                try:
                    local_expiry = datetime.fromisoformat(expires).astimezone()
                    line += f", valid until {local_expiry.strftime('%H:%M')}"
                except (TypeError, ValueError):
                    pass
            line += f"; {snap.get('pairingAttemptsRemaining', 0)} attempts left."
            self.bridge_code.set(line)
        else:
            self.bridge_code.set("")

        pending = int(snap.get("pendingBatches") or 0)
        detail = (
            f"Batches waiting for import review: {pending}."
            if pending else "No batches waiting for import review."
        )
        activity = self.bridge_activity.get().strip()
        if activity:
            detail += " " + activity
        self.bridge_detail.set(detail)
        self.bridge_pair_button.configure(state="normal" if snap.get("listening") else "disabled")
        self.bridge_unpair_button.configure(state="normal" if snap.get("paired") else "disabled")
        self.bridge_file_button.configure(state="normal")

    def create_account_pairing_code(self):
        bridge = getattr(self.app, "account_bridge", None)
        if bridge is None:
            return
        try:
            bridge.create_pairing_code()
        except (RuntimeError, OSError) as error:
            self.bridge_activity.set(f"Could not create a pairing code: {error}")
        else:
            self.bridge_activity.set(
                "Pairing code created. Enter it in the extension; successful pairing replaces "
                "any existing pairing."
            )
        self.refresh_bridge_status()

    def revoke_account_pairing(self):
        bridge = getattr(self.app, "account_bridge", None)
        if bridge is None:
            return
        snapshot = bridge.snapshot()
        if not snapshot.get("paired"):
            self.bridge_activity.set("There is no paired browser to revoke.")
            self.refresh_bridge_status(snapshot)
            return
        client = snapshot.get("client") or "the browser extension"
        if not messagebox.askyesno(
            "Revoke pairing",
            f"Revoke the account-import pairing for {client}?\n"
            "The extension will have to be paired again before it can send batches.",
            parent=self,
        ):
            return
        try:
            bridge.unpair()
        except OSError as error:
            self.bridge_activity.set(f"Could not revoke pairing: {error}")
        else:
            self.bridge_activity.set("Pairing revoked. The extension must be paired again.")
        self.refresh_bridge_status()

    def import_account_batch_file(self):
        bridge = getattr(self.app, "account_bridge", None)
        if bridge is None:
            return
        path = filedialog.askopenfilename(
            parent=self,
            title="Select account import batch file (usually in Downloads)",
            filetypes=[("Account import batch (JSON)", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        name = Path(path).name
        try:
            result = bridge.load_batch_file(path)
        except (OSError, ValueError) as error:
            messagebox.showerror(
                "Import account batch file", f"Could not load {name}:\n{error}", parent=self,
            )
            self.bridge_activity.set(f"Could not load {name}.")
        else:
            if result.get("duplicate"):
                self.bridge_activity.set(f"{name} was already received; it was not added again.")
            else:
                self.bridge_activity.set(f"Received {name}; it is waiting for import review.")
        self.refresh_bridge_status()

    def refresh(self):
        self.refresh_schedule_info()
        self.refresh_rejected_suggestions()
        try:
            current_props = self.app.ontology.node_type("Person").properties
        except KeyError:
            current_props = (PropertyDef("name", required=True),)
        signature = tuple((p.name, p.type, p.required) for p in current_props)
        if signature != self.person_props_signature:
            self.build_new_person_form()
        candidates = self.person_candidates()
        dt = self.app.data_tab
        previous = self.existing_var.get()
        self.existing_map = {dt.node_title(n): n for n in candidates}
        self.existing_by_name = {}
        for title, candidate in self.existing_map.items():
            pname = str(candidate["props"].get("name") or "")
            if pname and pname not in self.existing_by_name:
                self.existing_by_name[pname] = title
        values = list(self.existing_map)
        self.existing_combo.configure(values=values, state="readonly" if values else "disabled")
        self.refresh_active_database_label()

        owner = getattr(self.app, "owner", None) or {"type": "app"}
        assigned = self.app.owner_database(owner)
        self.owner_db_var.set(str(assigned) if assigned is not None else "")

        if owner.get("type") == "person":
            name = owner.get("name")
            current_owner_titles = [
                dt.node_title(n) for n in candidates if n["props"].get("name") == name
            ]
            in_dt = self.app.data_tab.owner_person_node() is not None
            location_note = "" if in_dt else " (Person node not in current database)"
            self.current_owner_text.set(f"Current owner: {name} (Person){location_note}")
            if previous not in self.existing_map:
                self.existing_var.set(current_owner_titles[0] if current_owner_titles else "")
        else:
            self.current_owner_text.set("Current owner: App (default)")
            if previous not in self.existing_map:
                self.existing_var.set(values[0] if values else "")
        self.refresh_bridge_status()


def gui_default_db():
    return DATABASE_FILE


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Ontology editor")
        self.geometry("1000x680")
        self.ontology = Ontology(NODE_TYPES, RELATIONSHIP_TYPES)
        self.owner = load_owner(SETTINGS_FILE)
        self.owner_databases = load_owner_databases(SETTINGS_FILE)
        startup_settings = load_settings(SETTINGS_FILE)
        self.generation_schedule = normalize_generation_schedule(
            startup_settings.get("generation_schedule")
        )
        if not startup_settings.get("generation_last_run"):
            baseline = datetime.now().isoformat(timespec="seconds")
            try:
                save_settings(SETTINGS_FILE, {
                    "generation_schedule": self.generation_schedule,
                    "generation_last_run": baseline,
                    "generation_last_attempt": baseline,
                })
            except OSError:
                pass
        self.generation_schedule_timer = None
        self.database_path = self.resolve_initial_database()
        self.account_bridge = account_bridge.AccountBridge(DATA_DIR / "account_bridge.json")
        try:
            self.account_bridge.start()
        except OSError:
            # The Settings tab shows the receiver error and the file fallback
            # remains usable. A busy port must not stop the rest of the app.
            pass
        self.account_bridge_timer = None
        self.account_bridge_revision = None
        self.active_db_var = tk.StringVar(value=f"Active database: {self.database_path}")
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True)
        self.editor_tab = EditorTab(self.notebook, self)
        self.data_tab = DataTab(self.notebook, self)
        self.settings_tab = SettingsTab(self.notebook, self)
        self.notebook.add(self.editor_tab, text="Ontology")
        self.notebook.add(self.data_tab, text="Data")
        self.notebook.add(self.settings_tab, text="Settings")
        self.notebook.bind("<<NotebookTabChanged>>", self.on_tab_change)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.load_startup_database()
        self.after(3000, self._generation_schedule_tick)
        self.account_bridge_timer = self.after(800, self._account_bridge_tick)

    def owner_database(self, owner=None):
        """Return the assigned database Path for an owner (default: current owner), or None."""
        value = (self.owner_databases or {}).get(owner_key(owner or self.owner))
        return Path(value) if value else None

    def assign_owner_database(self, owner, path):
        self.owner_databases[owner_key(owner)] = str(Path(path))
        try:
            save_settings(SETTINGS_FILE, {"owner_databases": self.owner_databases})
            return ""
        except OSError as error:
            return f" (Warning: could not save settings file: {error})"

    def clear_owner_database(self, owner):
        self.owner_databases.pop(owner_key(owner), None)
        try:
            save_settings(SETTINGS_FILE, {"owner_databases": self.owner_databases})
            return ""
        except OSError as error:
            return f" (Warning: could not save settings file: {error})"

    def set_active_database(self, path, persist=True):
        self.database_path = Path(path)
        if hasattr(self, "active_db_var"):
            self.active_db_var.set(f"Active database: {self.database_path}")
        if persist:
            try:
                save_settings(SETTINGS_FILE, {"active_database": str(self.database_path)})
            except OSError:
                pass

    def resolve_initial_database(self):
        """Startup database: owner's assigned DB if set and present, else last active DB, else default graph.db."""
        assigned = self.owner_database(self.owner)
        if assigned is not None and assigned.exists():
            return assigned
        saved_active = load_settings(SETTINGS_FILE).get("active_database")
        if isinstance(saved_active, str) and saved_active.strip():
            candidate = Path(saved_active.strip())
            if candidate.exists():
                return candidate
        if assigned is not None:
            return assigned
        return Path(DATABASE_FILE)

    def switch_database(self, path, confirm=True, allow_create=False):
        """Atomically switch active database and load it into the Data tab.

        Returns True on success, False if cancelled or the file could not be read.
        When allow_create is True and path does not exist yet, switches to an empty Data tab
        and a new database will be written on Save changes to database.
        """
        dt = self.data_tab
        path = Path(path)
        if path.is_dir():
            messagebox.showerror("Load database", f"{path} is a folder, not a database file.")
            return False
        dt.ensure_account_import_ontology_file()
        if path.exists():
            try:
                nodes, relationships = load_graph(path, dt.ontology())
            except (ValueError, sqlite3.Error, OSError) as error:
                messagebox.showerror("Load database", f"Could not load {path}:\n{error}")
                dt.status.set(f"Not loaded: could not read {path.name} ({error})")
                return False
            next_id = max((int(n["id"][1:]) for n in nodes), default=0) + 1
        else:
            if not allow_create:
                messagebox.showerror("Load database", f"Database file does not exist:\n{path}")
                dt.status.set(f"Not loaded: {path.name} does not exist")
                return False
            nodes, relationships, next_id = [], [], 1

        if confirm and dt.has_unsaved_changes() and not messagebox.askyesno(
            "Switch database",
            f"Switch to database {path}?\nUnsaved changes in the Data tab will be lost.",
        ):
            dt.status.set("Database switch cancelled.")
            return False

        dt.nodes = nodes
        dt.relationships = relationships
        dt.next_id = next_id
        dt.saved_data = copy.deepcopy((nodes, relationships))
        migrated = dt.migrate_account_import_nodes(refresh=False, announce=False)
        dt._load_migration_note = account_migration_text(migrated)
        dt.filter_label = None
        dt.filter_var.set("All")
        dt.selected_labels = []
        dt.set_lazy_view(True)
        dt.cancel_editing()
        dt.refresh_tree()
        if getattr(dt, "quick_active", None) is not None:
            dt.refresh_quick_suggestions(preserve=False)
        self.set_active_database(path)
        migration_note = f" {dt._load_migration_note}" if dt._load_migration_note else ""
        dt.status.set(
            f"Loaded {len(nodes)} nodes and {len(relationships)} relationships from {path}"
            + migration_note
        )
        if getattr(self, "settings_tab", None) is not None:
            self.settings_tab.refresh_active_database_label()
        return True

    def load_startup_database(self):
        """Automatically load the active database into the Data tab when the app opens."""
        db_file = self.database_path
        if not self.switch_database(db_file, confirm=False, allow_create=True):
            return False
        dt = self.data_tab
        if db_file.exists():
            shown_nodes = sum(1 for iid in dt.tree.get_children() if str(iid).startswith("node:"))
            migration_note = getattr(dt, "_load_migration_note", "")
            dt.status.set(
                f"Automatically loaded {len(dt.nodes)} nodes and {len(dt.relationships)} relationships from {db_file}. "
                f"Showing {shown_nodes} nodes — click a node to show its relationships and linked resources, "
                "or use 'Load full database' for everything."
                + (f" {migration_note}" if migration_note else "")
            )
        else:
            dt.status.set(
                f"Database {db_file} does not exist yet. Save changes to database will create it, or load another in Settings."
            )
        return True

    def set_generation_schedule(self, value):
        value = normalize_generation_schedule(value)
        self.generation_schedule = value
        updates = {"generation_schedule": value}
        settings = load_settings(SETTINGS_FILE)
        if not settings.get("generation_last_run"):
            baseline = datetime.now().isoformat(timespec="seconds")
            updates["generation_last_run"] = baseline
            updates["generation_last_attempt"] = baseline
        try:
            save_settings(SETTINGS_FILE, updates)
        except OSError:
            pass
        self.generation_state_changed()

    def generation_state_changed(self):
        """Re-arm the scheduler soon after a setting or data change."""
        try:
            if self.generation_schedule_timer:
                self.after_cancel(self.generation_schedule_timer)
        except tk.TclError:
            pass
        self.generation_schedule_timer = self.after(2000, self._generation_schedule_tick)

    def _generation_schedule_tick(self):
        self.generation_schedule_timer = None
        try:
            self._maybe_run_scheduled_generation()
        finally:
            try:
                self.generation_schedule_timer = self.after(60000, self._generation_schedule_tick)
            except tk.TclError:
                self.generation_schedule_timer = None

    def _maybe_run_scheduled_generation(self):
        dt = getattr(self, "data_tab", None)
        if dt is None or dt.generation_running:
            return
        dialog = getattr(dt, "generation_dialog", None)
        if dialog is not None:
            try:
                if dialog.winfo_exists():
                    return
            except tk.TclError:
                pass
        settings = load_settings(SETTINGS_FILE)
        schedule = normalize_generation_schedule(
            settings.get("generation_schedule", self.generation_schedule)
        )
        now = datetime.now()
        due = generation_due_at(schedule, settings.get("generation_last_run"))
        due_now = due is not None and now >= due
        pending_data = bool(settings.get("generation_pending_data"))
        if not due_now and not pending_data:
            return
        if settings.get("generation_last_error") and settings.get("generation_last_attempt"):
            try:
                last_attempt = datetime.fromisoformat(str(settings["generation_last_attempt"]))
                if now - last_attempt < timedelta(hours=1):
                    return
            except (TypeError, ValueError):
                pass
        if not dt.nodes and not dt.relationships:
            return
        dt.start_generation(scheduled=True)

    def _account_bridge_tick(self):
        """Refresh the Settings display after pairing, batch delivery or expiry.

        The HTTP receiver runs on a background thread, so Tk is only touched here
        on the main thread.
        """
        self.account_bridge_timer = None
        snapshot = self.account_bridge.snapshot()
        if snapshot["revision"] != self.account_bridge_revision:
            self.account_bridge_revision = snapshot["revision"]
            try:
                self.settings_tab.refresh_bridge_status(snapshot)
            except tk.TclError:
                pass
            data_tab = getattr(self, "data_tab", None)
            if data_tab is not None:
                try:
                    data_tab.refresh_account_import_label(snapshot)
                except tk.TclError:
                    pass
        try:
            self.account_bridge_timer = self.after(1000, self._account_bridge_tick)
        except tk.TclError:
            self.account_bridge_timer = None

    def on_tab_change(self, event=None):
        selected = self.notebook.select()
        if selected == str(self.data_tab):
            self.data_tab.build_form()
        elif selected == str(self.settings_tab):
            self.settings_tab.refresh()

    def on_close(self):
        if self.generation_schedule_timer:
            try:
                self.after_cancel(self.generation_schedule_timer)
            except tk.TclError:
                pass
            self.generation_schedule_timer = None
        if self.account_bridge_timer:
            try:
                self.after_cancel(self.account_bridge_timer)
            except tk.TclError:
                pass
            self.account_bridge_timer = None
        unsaved = []
        if self.editor_tab.has_unsaved_changes():
            unsaved.append("the Ontology tab (not saved to ontology.json)")
        if self.data_tab.has_unsaved_changes():
            unsaved.append("the Data tab (not saved to the database)")
        if unsaved and not messagebox.askyesno(
            "Unsaved changes",
            "Unsaved changes in " + " and ".join(unsaved) + ".\nClose anyway and lose them?",
        ):
            return
        try:
            self.account_bridge.stop()
        except OSError:
            pass
        self.destroy()


def main():
    App().mainloop()


if __name__ == "__main__":
    main()
