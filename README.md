# Graph knowledge

A small desktop program for defining a graph ontology and entering data that follows it. The data is saved to a SQLite database.

## Requirements

- Python 3.10 or later with tkinter included.
- No third-party packages. A virtual environment is in `venv`.

## Run

```
venv\Scripts\python.exe src\gui.py
```

## Folders

| Path | Contents |
|---|---|
| `src/` | The program code |
| `src/ontology.py` | The built-in default ontology (node types, properties and relationships) |
| `src/gui.py` | The window: the Ontology tab and the Data tab |
| `src/storage.py` | The SQLite table definitions and the save and load routines |
| `data/` | Saved files, created when first needed |
| `data/ontology.json` | The ontology as last saved from the Ontology tab. If it exists, it loads at start-up instead of the built-in default |
| `data/graph.db` | The SQLite database holding the saved data |
| `docs/` | Reference material |
| `docs/sqlite_schema.md` | Description of the database tables, how the ontology maps onto them and example queries |

## Using the program

- **Ontology tab:** edit node types and relationship types as plain text. *Apply* checks the text, *Save* writes `data/ontology.json`, and *Reset to defaults* returns to the ontology in `src/ontology.py`.
- **Data tab:** add nodes and relationships in the form at the top. The form offers only the labels and relationships the current ontology defines.
- **Editing data:** click a node or relationship in the list to load its current values into the form, change them and choose *Save changes*. The bold line above the form shows whether you are adding or editing, and *Cancel* returns to adding.
- **Relationships follow the node:** *Save changes* rewrites the existing node; it does not create a new one. If the node is in relationships and you change its name or labels, the program shows those relationships and asks you to confirm. It refuses a label change that would leave a relationship the ontology does not allow. To add a node that resembles an existing one, choose *Cancel* first.
- The Data tab lists every node and relationship. A row of filter buttons sits below the new-relationship fields: *All*, or one per node label from the ontology. A label shows only nodes with that label, plus every relationship they take part in, on either side. The row scrolls horizontally (scrollbar or mouse wheel) when the labels do not fit.
- The whole Data tab scrolls vertically (scrollbar on the right or mouse wheel), so long forms with many suggested relationships never hide the data list or the buttons.
- **Importing:** *Import* opens a dialog. *Edge browsing history (CSV)* reads a file with `DateTime`, `NavigatedToUrl` and `PageTitle` (column C) columns. It keeps one Resource per unique `name` (`PageTitle`, or the URL when the title is blank) with `type = browserHistory` and `lastVisited`/`url` from the most recent visit. It also creates one `Person -[INTERACTION]-> Resource` relationship for every visit row (`date` and full `dateTime`), stored newest-first. Re-importing replaces previous `INTERACTION` relationships. If the Data tab is empty and `data/graph.db` exists, importing loads `graph.db` first. Nothing is written until you choose *Save to database*.
- **Saving data:** *Save to database* writes everything listed in the Data tab to `data/graph.db`, replacing its previous content. *Load from database* reads it back.
- **Data checks:** saving is refused if a node uses a label the ontology does not define, a required property is empty, a value does not fit its type or range, a node's required-property identity conflicts with another node of the same label (one required property must be unique; two required properties must be unique as a pair), or a relationship joins two labels the ontology does not allow.

## Ontology text

Each line of the Ontology tab is one definition. `*` after a property marks it as required.

`:type` gives a property a type. The types are `str` (the default), `int`, `float`, `date` (entered as YYYY-MM-DD) and `list`.

A number property can have a range, and a unit shown in the form:

```
Label: property, required property*, number:int, score:float(0..100)[%]*, added:date, tags:list
Source RELATIONSHIP Target: property, required property*, score:float(0..100)[%]
```

`(0..100)` is the allowed range, lowest and highest value included. `[%]` is the unit, shown after the field name in the Data tab. A value outside the range is refused when it is entered.

A text property can be limited to a set list of values, written in braces:

```
Resource: name*, type:{movie, book, article}*, url
```

Only the listed values are accepted. In the Data tab the field offers the list in a drop-down and labels it `type* (one of movie, book, article)`. Matching is exact, so `Movie` is not accepted when the list has `movie`. A value that is not listed is refused when it is entered, and existing values that are not listed are treated the same as values of the wrong type (see below).

For example:

```
Topic: name*, description:list, importance:int
Resource SUPPORTS Idea: strength:float(0..100)[%]*
```

## Unsaved changes

When the window is closed, the program checks both tabs and asks before closing if anything would be lost. Choose *Yes* to close and lose the changes, or *No* to go back.

- *Ontology tab:* the text differs from what was last loaded or saved with *Save*. *Apply* and *Reset to defaults* do not count as saving.
- *Data tab:* the nodes or relationships differ from what was last loaded from or saved to the database, or a form holds typed values that have not been added with *Add node*, *Add relationship* or *Save changes*.

## Changing a property type

The type of a property is kept in the ontology, not in the database, so it can disagree with data that was saved earlier.

- Old values saved as plain text are converted when they are loaded, if the text fits the new type.
- A value that does not fit its type is kept as it is, and *Save to database* is refused until you correct it. The message names the item, the property and the value.
- To correct one, click the item in the Data tab, fix the value and choose *Save changes*. The Ontology tab gives the same warning when you apply a change that existing data does not fit.
