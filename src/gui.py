import copy
import csv
import json
import re
import sqlite3
import unicodedata
import tkinter as tk
from datetime import datetime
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
    node_identity,
    range_error,
    choice_error,
    value_matches,
)
from storage import load_graph, save_graph

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_FILE = DATA_DIR / "ontology.json"
DATABASE_FILE = DATA_DIR / "graph.db"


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
    data = json.loads(Path(path).read_text(encoding="utf-8"))

    def prop_def(p):
        fields = dict(p)
        fields["choices"] = tuple(fields.get("choices", ()))
        return PropertyDef(**fields)

    node_types = tuple(
        NodeType(n["name"], tuple(prop_def(p) for p in n["properties"])) for n in data["nodes"]
    )
    relationship_types = tuple(
        RelationshipType(r["name"], r["source"], r["target"], tuple(prop_def(p) for p in r.get("properties", [])))
        for r in data["relationships"]
    )
    return Ontology(node_types, relationship_types)


def save_file(ontology, path):
    nodes = [{"name": nt.name, "properties": [vars(p) for p in nt.properties]} for nt in ontology.node_types]
    relationships = [
        {
            "name": rt.name,
            "source": rt.source,
            "target": rt.target,
            "properties": [vars(p) for p in rt.properties],
        }
        for rt in ontology.relationship_types
    ]
    content = json.dumps({"nodes": nodes, "relationships": relationships}, indent=2)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(content, encoding="utf-8")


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
                "props": {"date": date, "dateTime": date_time},
            })
        # Most recent first; occurrences are already sorted newest-first.
        relationships[:] = new_rels + [r for r in relationships if r.get("type") != "INTERACTION"]
        added_interactions = len(new_rels)
    return new, updated, added_interactions, next_id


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
        self.suggestion_rows = {}
        self.editing = None
        self.kind = tk.StringVar(value="node")
        self.rel_choice = tk.StringVar()
        self.from_choice = tk.StringVar()
        self.to_choice = tk.StringVar()
        self.status = tk.StringVar()
        self.saved_data = ([], [])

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

        top = ttk.Frame(self.content)
        top.pack(fill="x", padx=8, pady=4)
        ttk.Label(top, text="Add:").pack(side="left")
        for text, value in (("Node", "node"), ("Relationship", "relationship")):
            ttk.Radiobutton(top, text=text, value=value, variable=self.kind, command=self.on_kind_change).pack(side="left", padx=8)

        self.mode = tk.StringVar()
        ttk.Label(self.content, textvariable=self.mode, anchor="w", font=("Segoe UI", 10, "bold")).pack(fill="x", padx=8, pady=2)
        self.form = ttk.Frame(self.content)
        self.form.pack(fill="x", padx=8, pady=4)
        self.suggestions_slot = ttk.Frame(self.content)
        self.suggestions_slot.pack(fill="x")
        self.suggestions_frame = ttk.LabelFrame(self.suggestions_slot, text="Suggested relationships to add with this node")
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
        buttons = ttk.Frame(self.content)
        buttons.pack(fill="x", padx=8, pady=4)
        ttk.Button(buttons, text="Delete selected", command=self.delete_selected).pack(side="left")
        ttk.Button(buttons, text="Import", command=self.open_import).pack(side="left", padx=16)
        ttk.Button(buttons, text="Load from database", command=self.load_from_database).pack(side="left")
        ttk.Button(buttons, text="Save to database", command=self.save_to_database).pack(side="left")
        ttk.Label(self.content, textvariable=self.status, anchor="w").pack(fill="x", padx=8, pady=4)

    def on_page_wheel(self, event):
        name = str(event.widget)
        if not (name == str(self.canvas) or name.startswith(str(self.content) + ".")):
            return
        if event.widget is self.tree:
            return
        self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def ontology(self):
        return self.app.ontology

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

    def make_property_entries(self, frame, properties, values):
        entries = {}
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
        state = {}
        for rel_type, row in self.suggestion_rows.items():
            state[rel_type] = {
                "enabled": row["enabled"].get(),
                "endpoint": row["endpoint"].get(),
                "values": {name: variable.get() for name, (variable, prop) in row["entries"].items()},
            }
        for child in self.suggestions_frame.winfo_children():
            child.destroy()
        self.suggestion_rows = {}
        if self.kind.get() != "node" or self.is_editing("node"):
            self.suggestions_frame.pack_forget()
            return
        labels = self.selected_labels
        suggestions = [
            rt for rt in self.ontology().relationship_types
            if rt.source in labels or rt.target in labels
        ]
        if not suggestions:
            self.suggestions_frame.pack_forget()
            return
        for rel_type in suggestions:
            saved = state.get(rel_type, {})
            new_is_source = rel_type.source in labels
            other_type = rel_type.target if new_is_source else rel_type.source
            matching = [self.node_title(node) for node in self.nodes if other_type in node["labels"]]
            if new_is_source:
                text = f"New {rel_type.source} -[{rel_type.name}]-> {rel_type.target}"
            else:
                text = f"{rel_type.source} -[{rel_type.name}]-> New {rel_type.target}"
            row = ttk.Frame(self.suggestions_frame)
            row.pack(fill="x", padx=6, pady=2)
            enabled = tk.BooleanVar(value=saved.get("enabled", False))
            ttk.Checkbutton(row, text=text, variable=enabled).grid(row=0, column=0, columnspan=2, sticky="w")
            endpoint = tk.StringVar(value=saved.get("endpoint", ""))
            values = dict(saved.get("values", {}))
            ttk.Label(row, text=f"Other {other_type} node").grid(row=1, column=0, sticky="w", padx=(20, 4))
            combo = ttk.Combobox(row, state="readonly" if matching else "disabled", values=matching, textvariable=endpoint, width=36)
            combo.grid(row=1, column=1, sticky="w")
            if endpoint.get() not in matching:
                endpoint.set("")
            entries = {}
            if rel_type.properties:
                props_frame = ttk.Frame(row)
                props_frame.grid(row=2, column=1, sticky="w")
                entries = self.make_property_entries(props_frame, rel_type.properties, values)
            self.suggestion_rows[rel_type] = {"enabled": enabled, "endpoint": endpoint, "entries": entries}
        ttk.Button(self.suggestions_frame, text="Add node with relationship(s)", command=lambda: self.add_node(True)).pack(anchor="w", padx=6, pady=4)
        self.suggestions_frame.pack(fill="x", padx=8, pady=4)

    def hide_suggestions(self):
        for child in self.suggestions_frame.winfo_children():
            child.destroy()
        self.suggestion_rows = {}
        self.suggestions_frame.pack_forget()

    def collect_suggested_relationships(self):
        found = []
        for rel_type, row in self.suggestion_rows.items():
            if not row["enabled"].get():
                continue
            new_is_source = rel_type.source in self.selected_labels
            other_type = rel_type.target if new_is_source else rel_type.source
            other_id = self.selected_node_id(row["endpoint"])
            if other_id is None:
                raise ValueError(f"{rel_line(rel_type)}: select an existing {other_type} node, or untick it")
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
            found.append((rel_type, "source" if new_is_source else "target", other_id, props))
        return found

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
        identifier = f"n{self.next_id}"
        self.next_id += 1
        self.nodes.append({"id": identifier, "labels": tuple(self.selected_labels), "props": props})
        for rel_type, side, other_id, rel_props in suggested:
            if side == "source":
                self.relationships.append({"source": identifier, "type": rel_type.name, "target": other_id, "props": rel_props})
            else:
                self.relationships.append({"source": other_id, "type": rel_type.name, "target": identifier, "props": rel_props})
        self.refresh_tree()
        if suggested:
            self.status.set(f"Added {identifier} with {len(suggested)} relationship(s)")
        else:
            self.status.set(f"Added {identifier}")
        self.prop_values = {}
        self.entries = {}
        self.suggestion_rows = {}
        self.on_labels_change()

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
        node["labels"] = labels
        node["props"] = props
        self.editing = None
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
        self.relationships.append({"source": from_id, "type": rel_name, "target": to_id, "props": props})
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

    def on_item_select(self, event=None):
        selection = self.tree.selection()
        if not selection:
            return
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

    def on_filter_wheel(self, event):
        self.filter_canvas.xview_scroll(-1 if event.delta > 0 else 1, "units")

    def refresh_tree(self):
        if not hasattr(self, "tree"):
            return
        self.tree.delete(*self.tree.get_children())
        selected = self.filter_label
        for node in self.nodes:
            if selected is not None and selected not in node["labels"]:
                continue
            self.tree.insert("", "end", iid=f"node:{node['id']}", values=("Node", self.node_title(node)))
        for index, rel in enumerate(self.relationships):
            source = self.node_by_id(rel["source"])
            target = self.node_by_id(rel["target"])
            if source is None or target is None:
                continue
            if selected is not None and selected not in source["labels"] and selected not in target["labels"]:
                continue
            self.tree.insert("", "end", iid=f"rel:{index}", values=("Relationship", self.describe_relationship(rel)))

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
        for rel in self.relationships:
            source = self.node_by_id(rel["source"])
            target = self.node_by_id(rel["target"])
            allowed = [
                rt for rt in ontology.relationship_types
                if rt.name == rel["type"] and rt.source in source["labels"] and rt.target in target["labels"]
            ]
            if not allowed:
                raise ValueError(f"{self.describe_relationship(rel)} is not allowed by the ontology")
            for prop in allowed[0].properties:
                if prop.required and not rel["props"].get(prop.name):
                    raise ValueError(f"{self.describe_relationship(rel)}: '{prop.name}' is required")
                check_type(self.describe_relationship(rel), prop, rel["props"].get(prop.name))

    def describe_relationship(self, rel):
        source = self.node_by_id(rel["source"])
        target = self.node_by_id(rel["target"])
        text = f"{self.node_title(source)} -[{rel['type']}]-> {self.node_title(target)}"
        if rel["props"]:
            text += " {" + ", ".join(f"{name}={format_value(value)}" for name, value in rel["props"].items()) + "}"
        return text

    def open_import(self):
        dialog = tk.Toplevel(self)
        dialog.title("Import")
        ttk.Label(dialog, text="Source").grid(row=0, column=0, sticky="w", padx=8, pady=4)
        source = tk.StringVar(value="Edge browsing history (CSV)")
        ttk.Combobox(
            dialog, state="readonly", values=["Edge browsing history (CSV)"], textvariable=source, width=32
        ).grid(row=0, column=1, padx=8, pady=4)
        buttons = ttk.Frame(dialog)
        buttons.grid(row=1, column=0, columnspan=2, sticky="w", padx=8, pady=4)
        ttk.Button(buttons, text="Import", command=lambda: self.run_import(dialog, source.get())).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="left", padx=4)

    def run_import(self, dialog, source):
        dialog.destroy()
        if source != "Edge browsing history (CSV)":
            return
        path = filedialog.askopenfilename(filetypes=[("CSV", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        try:
            self.import_history(path)
        except (OSError, ValueError, csv.Error) as error:
            messagebox.showerror("Import", f"Could not import {Path(path).name}: {error}")

    def import_history(self, path):
        visits_by_name, occurrences = parse_history_csv(path)
        loaded_db = False
        if not self.nodes and not self.relationships and DATABASE_FILE.exists():
            try:
                self.read_database()
            except (ValueError, sqlite3.Error, OSError) as error:
                self.status.set(f"Not imported: could not load {DATABASE_FILE.name} first ({error})")
                return
            loaded_db = True
        person_id = pick_person_id(self.nodes)
        new, updated, interactions, self.next_id = merge_history_visits(
            self.nodes, self.relationships, visits_by_name, occurrences, self.next_id, person_id
        )
        if self.editing is not None or self.entries:
            self.cancel_editing()
        self.refresh_tree()
        prefix = f"Loaded {DATABASE_FILE.name} into the empty Data tab first. " if loaded_db else ""
        person_note = "" if person_id is not None else " No Person node found, so no INTERACTION relationships were created."
        self.status.set(
            f"{prefix}Imported {len(occurrences)} visits ({len(visits_by_name)} unique resource names): "
            f"{new} new resources, {updated} updated, {interactions} INTERACTION relationships created.{person_note} "
            "Use Save to database to keep them."
        )

    def save_to_database(self):
        try:
            self.validate_data()
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            save_graph(DATABASE_FILE, self.nodes, self.relationships, self.ontology())
        except (ValueError, sqlite3.Error, OSError) as error:
            self.status.set(f"Not saved: {error}")
            return
        self.saved_data = copy.deepcopy((self.nodes, self.relationships))
        self.status.set(f"Saved {len(self.nodes)} nodes and {len(self.relationships)} relationships to {DATABASE_FILE.name}")

    def read_database(self):
        self.nodes, self.relationships = load_graph(DATABASE_FILE, self.ontology())
        self.next_id = max((int(node["id"][1:]) for node in self.nodes), default=0) + 1
        self.saved_data = copy.deepcopy((self.nodes, self.relationships))

    def load_from_database(self):
        if not DATABASE_FILE.exists():
            self.status.set(f"{DATABASE_FILE.name} does not exist yet")
            return
        if (self.nodes or self.relationships) and not messagebox.askyesno(
            "Load from database", "Replace the data listed in this tab with the database content?"
        ):
            return
        try:
            self.read_database()
        except (ValueError, sqlite3.Error, OSError) as error:
            self.status.set(f"Not loaded: {error}")
            return
        self.refresh_tree()
        self.status.set(f"Loaded {len(self.nodes)} nodes and {len(self.relationships)} relationships from {DATABASE_FILE.name}")
        self.cancel_editing()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Ontology editor")
        self.geometry("1000x680")
        self.ontology = Ontology(NODE_TYPES, RELATIONSHIP_TYPES)
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True)
        self.editor_tab = EditorTab(self.notebook, self)
        self.data_tab = DataTab(self.notebook, self)
        self.notebook.add(self.editor_tab, text="Ontology")
        self.notebook.add(self.data_tab, text="Data")
        self.notebook.bind("<<NotebookTabChanged>>", self.on_tab_change)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def on_tab_change(self, event=None):
        if self.notebook.select() == str(self.data_tab):
            self.data_tab.build_form()

    def on_close(self):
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
        self.destroy()


def main():
    App().mainloop()


if __name__ == "__main__":
    main()
