import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

PROPERTY_TYPES = ("str", "int", "float", "date", "list")

ITEM_TYPES = ("device", "clothing", "health", "household", "grocery", "book", "other")


def range_error(value, low, high):
    """Return a message when a number is outside the range, or None when it fits."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if (low is not None and value < low) or (high is not None and value > high):
        lower = format(low, "g") if low is not None else "any"
        upper = format(high, "g") if high is not None else "any"
        return f"must be between {lower} and {upper}"
    return None


def choice_error(value, choices):
    """Return a message when a value is not one of the allowed choices, or None when it is."""
    if not choices or value in choices:
        return None
    return f"must be one of {', '.join(choices)}, found '{value}'"


def convert_value(text, prop_type, low=None, high=None):
    """Turn the text typed in a form field into a value of the given type."""
    text = text.strip()
    if prop_type == "int":
        try:
            number = int(text)
        except ValueError:
            raise ValueError(f"'{text}' is not a whole number") from None
    elif prop_type == "float":
        try:
            number = float(text)
        except ValueError:
            raise ValueError(f"'{text}' is not a number") from None
    else:
        number = None
    if number is not None:
        problem = range_error(number, low, high)
        if problem:
            raise ValueError(f"'{text}' {problem}")
        return number
    if prop_type == "date":
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            raise ValueError(f"'{text}' is not a date; use YYYY-MM-DD") from None
    return text


def value_matches(value, prop_type):
    """Return True when an existing value can be stored as the given type."""
    if prop_type == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if prop_type == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if prop_type == "date":
        if not isinstance(value, str):
            return False
        try:
            convert_value(value, "date")
            return True
        except (ValueError, TypeError):
            return False
    if prop_type == "list":
        return isinstance(value, list)
    return True


def required_key(ontology, labels):
    """Return (label, prop_names) for the first label that defines required properties, else None."""
    for label in labels:
        try:
            node_type = ontology.node_type(label)
        except KeyError:
            continue
        names = tuple(prop.name for prop in node_type.required_properties())
        if names:
            return label, names
    return None


def node_identity(node, ontology):
    labels = node["labels"]
    props = node["props"]
    # Imported resources carry their own stable identity. This lets the same film
    # or product name exist once for each source without the manual-entry
    # name/type uniqueness rule merging records that came from different places.
    for provenance_label in ("Resource", "Item"):
        if provenance_label not in labels:
            continue
        source = props.get("source")
        source_id = props.get("sourceId")
        if (
            isinstance(source, str) and source.strip()
            and isinstance(source_id, str) and source_id.strip()
        ):
            return provenance_label, ("source", "sourceId"), (source, source_id)
    key = required_key(ontology, labels)
    if key is None:
        return None
    label, names = key
    values = tuple(props.get(name) for name in names)
    if any(value in (None, "", []) for value in values):
        return None
    return label, names, values


@dataclass(frozen=True)
class PropertyDef:
    name: str
    type: str = "str"
    required: bool = False
    low: float | None = None
    high: float | None = None
    unit: str = ""
    choices: tuple[str, ...] = ()

    def describe(self):
        """Return the type as shown after the property name, for example 'float, 0..100 %'."""
        parts = [self.type]
        if self.choices:
            parts[0] = "one of " + ", ".join(self.choices)
        if self.low is not None or self.high is not None:
            low_text = format(self.low, "g") if self.low is not None else "any"
            high_text = format(self.high, "g") if self.high is not None else "any"
            parts.append(f"{low_text}..{high_text}")
        if self.unit:
            parts[-1] += " " + self.unit
        return ", ".join(parts)


@dataclass(frozen=True)
class NodeType:
    name: str
    properties: tuple[PropertyDef, ...] = ()

    def required_properties(self):
        return tuple(prop for prop in self.properties if prop.required)


@dataclass(frozen=True)
class RelationshipType:
    name: str
    source: str
    target: str
    properties: tuple[PropertyDef, ...] = ()


NODE_TYPES: tuple[NodeType, ...] = (
    NodeType("Project", (PropertyDef("name", required=True), PropertyDef("folder"))),
    NodeType("Question", (
        PropertyDef("is", required=True),
        PropertyDef("promptType", choices=("prompt", "system", "user")),
    )),
    NodeType("Activity", (PropertyDef("name", required=True),)),
    NodeType("Topic", (
        PropertyDef("name", required=True),
        PropertyDef("description"),
        PropertyDef("keywords", "list"),
        PropertyDef("status"),
        PropertyDef("origin"),
    )),
    NodeType("Person", (PropertyDef("name", required=True),)),
    NodeType("Goal", (PropertyDef("is", required=True),)),
    NodeType("Idea", (PropertyDef("is", required=True),)),
    NodeType("Resource", (
        PropertyDef("name", required=True),
        PropertyDef("url"),
        PropertyDef("type"),
        PropertyDef("source"),
        PropertyDef("sourceId"),
        PropertyDef("description"),
        PropertyDef("keywords", "list"),
        PropertyDef("lastVisited", "date"),
        PropertyDef("channel"),
        PropertyDef("folder"),
        PropertyDef("watchCount", "int"),
        PropertyDef("watchDays", "int"),
        PropertyDef("searchContext"),
    )),
    NodeType("Item", (
        PropertyDef("name", required=True),
        PropertyDef("type", required=True, choices=ITEM_TYPES),
        PropertyDef("url"),
        PropertyDef("description"),
        PropertyDef("categories", "list"),
        PropertyDef("source"),
        PropertyDef("sourceId"),
    )),
    NodeType("Genre", (PropertyDef("name", required=True), PropertyDef("origin"))),
    NodeType("Place", (
        PropertyDef("name", required=True),
        PropertyDef("address"),
        PropertyDef("category"),
        PropertyDef("url"),
        PropertyDef("lastVisited", "date"),
        PropertyDef("visitCount", "int"),
    )),
)

PERSON_CONNECTION_TYPES = ("partner", "family", "friend", "colleague", "follows", "admires", "dislikes")

RELATIONSHIP_TYPES: tuple[RelationshipType, ...] = tuple(
    RelationshipType(name, source, target)
    for name, source, target in (
        ("ABOUT", "Question", "Project"),
        ("ABOUT", "Question", "Topic"),
        ("ABOUT", "Question", "Activity"),
        ("ABOUT", "Topic", "Question"),
        ("ABOUT", "Topic", "Idea"),
        ("ABOUT", "Idea", "Question"),
        ("ABOUT", "Resource", "Project"),
        ("ANSWERS", "Resource", "Question"),
        ("USES", "Resource", "Question"),
        ("PART_OF", "Project", "Activity"),
        ("HAS", "Project", "Topic"),
        ("HAS", "Project", "Resource"),
        ("HAS", "Person", "Goal"),
        ("HAS", "Activity", "Goal"),
        ("HAS", "Goal", "Activity"),
        ("RELATED_TO", "Activity", "Activity"),
        ("RELEVANT_TO", "Topic", "Activity"),
        ("ENJOYS", "Person", "Activity"),
        ("SUPPORTS", "Activity", "Goal"),
        ("SUPPORTS", "Goal", "Activity"),
        ("SUPPORTS", "Activity", "Idea"),
        ("SUPPORTS", "Resource", "Idea"),
        ("SUPPORTS", "Resource", "Goal"),
    )
) + (
    RelationshipType("ABOUT", "Resource", "Topic", (PropertyDef("origin"),)),
    RelationshipType("BELONGS_TO", "Resource", "Genre", (PropertyDef("origin"),)),
    RelationshipType(
        "ABOUT",
        "Item",
        "Topic",
        (
            PropertyDef("strength", "float", required=True, low=0.0, high=100.0),
            PropertyDef("origin"),
        ),
    ),
    RelationshipType(
        "BELONGS_TO",
        "Item",
        "Genre",
        (
            PropertyDef("strength", "float", required=True, low=0.0, high=100.0),
            PropertyDef("origin"),
        ),
    ),
    RelationshipType("PUBLISHED_BY", "Resource", "Resource"),
    RelationshipType("RELATED_TO", "Topic", "Topic", (PropertyDef("origin"),)),
    RelationshipType("INTERESTED_IN", "Person", "Topic", (PropertyDef("origin"),)),
    RelationshipType("INTERESTED_IN", "Person", "Genre", (PropertyDef("origin"),)),
    RelationshipType(
        "RELATED_TO",
        "Person",
        "Person",
        (PropertyDef("type", choices=PERSON_CONNECTION_TYPES),),
    ),
    RelationshipType(
        "FOLLOWS",
        "Person",
        "Resource",
        (
            PropertyDef("watchCount", "int"),
            PropertyDef("lastWatched", "date"),
            PropertyDef("likedCount", "int"),
        ),
    ),
    RelationshipType(
        "VISITED",
        "Person",
        "Place",
        (
            PropertyDef("count", "int"),
            PropertyDef("first", "date"),
            PropertyDef("last", "date"),
        ),
    ),
    RelationshipType("SAVED", "Person", "Place"),
    RelationshipType(
        "CONTAINS",
        "Resource",
        "Item",
        (
            PropertyDef("dateAdded", "date"),
            PropertyDef("quantity", "int"),
        ),
    ),
    RelationshipType(
        "PURCHASED",
        "Person",
        "Item",
        (
            PropertyDef("count", "int"),
            PropertyDef("first", "date"),
            PropertyDef("last", "date"),
        ),
    ),
)


@dataclass
class Ontology:
    node_types: tuple[NodeType, ...] = field(default_factory=lambda: NODE_TYPES)
    relationship_types: tuple[RelationshipType, ...] = field(
        default_factory=lambda: RELATIONSHIP_TYPES
    )

    def validate(self) -> None:
        names = [nt.name for nt in self.node_types]
        duplicates = {n for n in names if names.count(n) > 1}
        if duplicates:
            raise ValueError(f"duplicate node types: {sorted(duplicates)}")
        for owner in self.node_types + self.relationship_types:
            for prop in owner.properties:
                if prop.type not in PROPERTY_TYPES:
                    raise ValueError(f"unknown type '{prop.type}' for property '{prop.name}'")
                if (prop.low is not None or prop.high is not None) and prop.type not in ("int", "float"):
                    raise ValueError(f"a range is only allowed on an int or float property: '{prop.name}'")
                if prop.low is not None and prop.high is not None and prop.low > prop.high:
                    raise ValueError(f"the range of '{prop.name}' starts after it ends")
                if prop.unit and prop.low is None and prop.high is None:
                    raise ValueError(f"'{prop.name}': a unit is written after a range, for example (0..100)[%]")
                if prop.choices:
                    if prop.type != "str":
                        raise ValueError(f"a choice list is only allowed on a text property: '{prop.name}'")
                    repeats = {c for c in prop.choices if prop.choices.count(c) > 1}
                    if repeats:
                        raise ValueError(f"'{prop.name}' lists the same choice twice: {', '.join(sorted(repeats))}")
        for rt in self.relationship_types:
            for endpoint in (rt.source, rt.target):
                if endpoint not in names:
                    raise ValueError(
                        f"relationship {rt.name} references unknown node type {endpoint}"
                    )

    def node_type(self, name: str) -> NodeType:
        for nt in self.node_types:
            if nt.name == name:
                return nt
        raise KeyError(name)

    def relationships_from(self, node: str) -> list[RelationshipType]:
        return [rt for rt in self.relationship_types if rt.source == node]

    def relationships_to(self, node: str) -> list[RelationshipType]:
        return [rt for rt in self.relationship_types if rt.target == node]

    def summary(self) -> str:
        lines = ["Node types:"]
        for nt in self.node_types:
            props = ", ".join(f"{p.name}{'*' if p.required else ''}" for p in nt.properties)
            outgoing = len(self.relationships_from(nt.name))
            incoming = len(self.relationships_to(nt.name))
            lines.append(f"  {nt.name:12} [{props}]  in={incoming} out={outgoing}")
        lines.append("Relationship types:")
        for rt in self.relationship_types:
            lines.append(f"  ({rt.source}) -[{rt.name}]-> ({rt.target})")
        lines.append(f"{len(self.node_types)} node types, {len(self.relationship_types)} relationships")
        lines.append("* = required")
        return "\n".join(lines)


def ontology_to_dict(ontology: Ontology) -> dict:
    """Return the JSON-compatible representation stored in ontology.json."""
    return {
        "nodes": [
            {"name": node_type.name, "properties": [vars(prop) for prop in node_type.properties]}
            for node_type in ontology.node_types
        ],
        "relationships": [
            {
                "name": relationship.name,
                "source": relationship.source,
                "target": relationship.target,
                "properties": [vars(prop) for prop in relationship.properties],
            }
            for relationship in ontology.relationship_types
        ],
    }


def ontology_from_dict(data: dict) -> Ontology:
    """Build an Ontology from the representation used in ontology.json."""
    def prop_def(value):
        fields = dict(value)
        fields["choices"] = tuple(fields.get("choices", ()))
        return PropertyDef(**fields)

    return Ontology(
        tuple(
            NodeType(node["name"], tuple(prop_def(prop) for prop in node.get("properties", ())))
            for node in data["nodes"]
        ),
        tuple(
            RelationshipType(
                relationship["name"],
                relationship["source"],
                relationship["target"],
                tuple(prop_def(prop) for prop in relationship.get("properties", ())),
            )
            for relationship in data["relationships"]
        ),
    )


def load_ontology(path) -> Ontology:
    """Read an ontology JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return ontology_from_dict(data)


def save_ontology(ontology: Ontology, path) -> None:
    """Write an ontology JSON file, creating its folder when needed."""
    content = json.dumps(ontology_to_dict(ontology), indent=2) + "\n"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def build_ontology() -> Ontology:
    ontology = Ontology()
    ontology.validate()
    return ontology


def main() -> None:
    ontology = build_ontology()
    print(ontology.summary())


if __name__ == "__main__":
    main()
