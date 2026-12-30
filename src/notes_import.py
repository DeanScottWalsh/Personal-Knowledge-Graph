"""Read local note files (.txt, .md, .docx, .pdf) and merge them as Resource nodes."""

import logging
import os
import re
import sys
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime
from pathlib import Path
from xml.etree import ElementTree

from ontology import node_identity

NOTE_EXTENSIONS = (".txt", ".md", ".docx", ".pdf")
MAX_DESCRIPTION_CHARS = 20_000

WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

# pypdf logs many non-fatal warnings for PDFs it still reads successfully.
logging.getLogger("pypdf").setLevel(logging.ERROR)


def clean_text(text):
    """Normalise line endings and collapse runs of blank lines."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def truncate_text(text, limit=MAX_DESCRIPTION_CHARS):
    if limit is None or len(text) <= limit:
        return text
    marker = "\n… (truncated)"
    if limit <= len(marker):
        return text[:limit]
    return text[:limit - len(marker)].rstrip() + marker


def short_error(error):
    """Return a short one-line reason suitable for a warning dialog."""
    message = str(error).strip().splitlines()
    detail = message[0][:200] if message and message[0] else error.__class__.__name__
    return detail


def read_text_file(path):
    """Read a UTF-8 text/markdown file, falling back to Windows ANSI for legacy files."""
    raw = Path(path).read_bytes()
    try:
        return clean_text(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        return clean_text(raw.decode("cp1252", errors="replace"))


def read_docx_text(path):
    """Extract paragraph and table text from a .docx file using only the standard library."""
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ValueError("not a valid .docx file (corrupt zip archive)") from None
    with archive:
        try:
            xml_bytes = archive.read("word/document.xml")
        except KeyError:
            raise ValueError("not a valid .docx file (missing word/document.xml)") from None
    try:
        root = ElementTree.fromstring(xml_bytes)
    except ElementTree.ParseError as error:
        raise ValueError(f"could not parse .docx document XML: {short_error(error)}") from None

    paragraphs = []
    for paragraph in root.iter(f"{WORD_NS}p"):
        parts = []
        for element in paragraph.iter():
            if element.tag == f"{WORD_NS}t":
                parts.append(element.text or "")
            elif element.tag == f"{WORD_NS}tab":
                parts.append("\t")
            elif element.tag in (f"{WORD_NS}br", f"{WORD_NS}cr"):
                parts.append("\n")
        text = "".join(parts).strip()
        if text:
            paragraphs.append(text)
    return clean_text("\n".join(paragraphs))


def read_pdf_text(path, max_chars=MAX_DESCRIPTION_CHARS):
    """Extract text from a PDF with pypdf, stopping once max_chars is reached."""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ValueError(
            f"pypdf is not installed for the Python running this app ({sys.executable}). "
            f'Install it with: "{sys.executable}" -m pip install -r requirements.txt'
        ) from None

    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                unlocked = reader.decrypt("")
            except Exception:
                unlocked = 0
            if not unlocked:
                raise ValueError("PDF is password-protected")
    except ValueError:
        raise
    except Exception as error:
        raise ValueError(f"could not open PDF: {short_error(error)}") from None

    chunks = []
    total = 0
    try:
        pages = reader.pages
        for index in range(len(pages)):
            try:
                text = pages[index].extract_text() or ""
            except Exception:
                continue
            text = text.strip()
            if text:
                chunks.append(text)
                total += len(text) + 2
            if max_chars is not None and total > max_chars:
                break
    except Exception as error:
        if not chunks:
            raise ValueError(f"could not read PDF pages: {short_error(error)}") from None
    return clean_text("\n\n".join(chunks))


def read_note_text(path, max_chars=MAX_DESCRIPTION_CHARS):
    """Return the text content of a .txt, .md, .docx or .pdf file."""
    suffix = Path(path).suffix.lower()
    if suffix in (".txt", ".md"):
        text = read_text_file(path)
    elif suffix == ".docx":
        text = read_docx_text(path)
    elif suffix == ".pdf":
        text = read_pdf_text(path, max_chars=max_chars)
    else:
        raise ValueError(f"unsupported note file type '{suffix}'")
    return truncate_text(text, max_chars)


def collect_note_files(paths, recursive=True):
    """Expand files and folders into a sorted, de-duplicated list of supported note files."""
    found = {}
    for entry in paths:
        text = str(entry).strip().strip('"')
        if not text:
            continue
        path = Path(text).expanduser()
        if path.is_dir():
            iterator = path.rglob("*") if recursive else path.iterdir()
            for candidate in iterator:
                if candidate.is_file() and candidate.suffix.lower() in NOTE_EXTENSIONS:
                    resolved = candidate.resolve()
                    found[os.path.normcase(str(resolved))] = resolved
        elif path.is_file() and path.suffix.lower() in NOTE_EXTENSIONS:
            resolved = path.resolve()
            found[os.path.normcase(str(resolved))] = resolved
    return sorted(found.values(), key=lambda p: str(p).lower())


def normalize_file_path(value):
    """Return a comparable absolute path for a stored file path or file:// URL."""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.lower().startswith("file:"):
        parsed = urllib.parse.urlparse(text)
        text = urllib.request.url2pathname(parsed.path)
    return os.path.normcase(str(Path(text).resolve()))


def note_mtime_parts(path):
    """Return (YYYY-MM-DD date, ISO datetime to seconds) for a file's last-modified timestamp."""
    dt = datetime.fromtimestamp(Path(path).stat().st_mtime)
    return dt.date().isoformat(), dt.isoformat(timespec="seconds")


def merge_note_files(
    nodes,
    files,
    next_id,
    ontology,
    max_chars=MAX_DESCRIPTION_CHARS,
    relationships=None,
    person_id=None,
    project_ids=None,
    upload_date=None,
):
    """Create or update Resource nodes of type 'notes' for the given local files.

    Matching is by file path (stored in 'url'), so re-importing updates notes in place
    and keeps their relationships. Names default to the filename; when two different
    files share a filename, a disambiguating folder prefix is used so (name, type) stays unique.
    savedDate is the upload date (first import date); existing notes keep their savedDate.

    When relationships is given, each imported note also gets one Person -[INTERACTION]-> Resource
    edge with kind='modified', date/dateTime from the file's mtime (updated in place on re-import),
    and, for each id in project_ids, a Project -[HAS]-> Resource edge if not already present.

    Returns (new, updated, unchanged, next_id, errors, info) where errors is a list of
    (filename, reason) and info holds has_added, mod_added, mod_updated and note_nodes.
    """
    if upload_date is None:
        upload_date = date.today().isoformat()
    by_path = {}
    used_identities = {}
    for node in nodes:
        if "Resource" not in node["labels"]:
            continue
        props = node["props"]
        if props.get("type") == "notes":
            norm = normalize_file_path(props.get("url"))
            if norm and norm not in by_path:
                by_path[norm] = node
        identity = node_identity(node, ontology)
        if identity is not None:
            used_identities.setdefault(identity, node)

    def identity_for(props):
        candidate = {"id": None, "labels": ("Resource",), "props": props}
        return node_identity(candidate, ontology)

    def free_name(base_props, node, preferred):
        candidates = [preferred, f"{Path(base_props['url']).parent.name}/{preferred}"]
        for candidate in candidates:
            props = {**base_props, "name": candidate}
            identity = identity_for(props)
            owner = used_identities.get(identity) if identity is not None else None
            if owner is None or owner is node:
                return candidate
        stem_candidate = candidates[-1]
        counter = 2
        while True:
            candidate = f"{stem_candidate} ({counter})"
            props = {**base_props, "name": candidate}
            identity = identity_for(props)
            owner = used_identities.get(identity) if identity is not None else None
            if owner is None or owner is node:
                return candidate
            counter += 1

    def register_identity(node):
        identity = node_identity(node, ontology)
        if identity is not None:
            used_identities[identity] = node

    def unregister_identity(node):
        identity = node_identity(node, ontology)
        if identity is not None and used_identities.get(identity) is node:
            del used_identities[identity]

    node_ids = {node["id"] for node in nodes}
    mod_rel_index = {}
    if relationships is not None and person_id is not None:
        for rel in relationships:
            if (
                rel.get("type") == "INTERACTION"
                and rel.get("source") == person_id
                and rel.get("props", {}).get("kind") == "modified"
            ):
                mod_rel_index[rel["target"]] = rel
    existing_has = set()
    if relationships is not None and project_ids:
        for rel in relationships:
            if rel.get("type") == "HAS":
                existing_has.add((rel["source"], rel["target"]))

    new = updated = unchanged = 0
    has_added = mod_added = mod_updated = 0
    note_nodes = []
    errors = []
    for file_path in files:
        path = Path(file_path).resolve()
        norm = normalize_file_path(path)
        node = by_path.get(norm)
        existing_saved = node["props"].get("savedDate") if node is not None else None
        base_props = {
            "type": "notes",
            "url": str(path),
            "savedDate": str(existing_saved) if existing_saved else upload_date,
        }
        mtime_date = mtime_dt = None
        try:
            mtime_date, mtime_dt = note_mtime_parts(path)
        except OSError:
            pass
        text = None
        try:
            text = read_note_text(path, max_chars=max_chars)
            if not text and path.suffix.lower() == ".pdf":
                errors.append((path.name, "no extractable text (PDF may be scanned images without a text layer)"))
        except Exception as error:
            errors.append((path.name, short_error(error)))

        props = dict(node["props"]) if node is not None else {}
        props.update(base_props)
        if text is not None:
            if text:
                props["description"] = text
            else:
                props.pop("description", None)
        props["name"] = free_name(base_props, node, path.name)

        if node is None:
            node = {"id": f"n{next_id}", "labels": ("Resource",), "props": props}
            next_id += 1
            nodes.append(node)
            by_path[norm] = node
            register_identity(node)
            new += 1
        else:
            unregister_identity(node)
            if props != node["props"]:
                node["props"].clear()
                node["props"].update(props)
                updated += 1
            else:
                unchanged += 1
            register_identity(node)
        note_nodes.append(node)

        if relationships is not None:
            if person_id is not None and mtime_date is not None and mtime_dt is not None:
                rel_props = {"kind": "modified", "date": mtime_date, "dateTime": mtime_dt}
                existing_rel = mod_rel_index.get(node["id"])
                if existing_rel is None:
                    rel = {
                        "source": person_id,
                        "type": "INTERACTION",
                        "target": node["id"],
                        "props": rel_props,
                    }
                    relationships.append(rel)
                    mod_rel_index[node["id"]] = rel
                    mod_added += 1
                else:
                    if any(existing_rel["props"].get(k) != v for k, v in rel_props.items()):
                        existing_rel["props"].update(rel_props)
                        mod_updated += 1

            if project_ids:
                for project_id in project_ids:
                    if not project_id or project_id not in node_ids:
                        continue
                    key = (project_id, node["id"])
                    if key not in existing_has:
                        relationships.append({
                            "source": project_id,
                            "type": "HAS",
                            "target": node["id"],
                            "props": {},
                        })
                        existing_has.add(key)
                        has_added += 1

    info = {
        "has_added": has_added,
        "mod_added": mod_added,
        "mod_updated": mod_updated,
        "person_id": person_id,
        "note_nodes": note_nodes,
    }
    return new, updated, unchanged, next_id, errors, info
