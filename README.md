# Graph knowledge

A small desktop program for defining a graph ontology and entering data that follows it. The data is saved to a SQLite database.

## Requirements

- Python 3.10 or later with tkinter included.
- Two third-party packages used only for reading PDF text during notes import, listed in `requirements.txt`: `pypdf` and `fonttools` (which `pypdf` uses to decode certain embedded fonts accurately). Both are installed in the system `python` and in the `venv` virtual environment. They must be installed for the same Python interpreter that runs the program. To install them for whichever Python you use, run `python -m pip install -r requirements.txt` (or `venv\Scripts\python.exe -m pip install -r requirements.txt` for `venv`). Everything else uses the standard library.

## Run

```
python src\gui.py
```

or with the virtual environment:

```
venv\Scripts\python.exe src\gui.py
```

## Folders

| Path | Contents |
|---|---|
| `src/` | The program code |
| `src/ontology.py` | The built-in default ontology (node types, properties and relationships) |
| `src/gui.py` | The window: the Ontology tab, the Data tab and the Settings tab |
| `src/storage.py` | The SQLite table definitions and the save and load routines |
| `data/` | Saved files, created when first needed |
| `data/ontology.json` | The ontology as last saved from the Ontology tab. If it exists, it loads at start-up instead of the built-in default |
| `data/graph.db` | The default SQLite database holding the saved data |
| `data/settings.json` | App settings: chosen owner (`owner`), database assigned per owner (`owner_databases`), last active database (`active_database`), and Takeout negative preferences (`negative_preferences`); updated immediately by the Settings tab, database switches and Takeout import |
| `docs/` | Reference material |
| `docs/sqlite_schema.md` | Description of the database tables, how the ontology maps onto them and example queries |

## Using the program

- **Ontology tab:** edit node types and relationship types as plain text. *Apply* checks the text, *Save* writes `data/ontology.json`, and *Reset to defaults* returns to the ontology in `src/ontology.py`.
- **Data tab:** add nodes and relationships in the form at the top. The form offers only the labels and relationships the current ontology defines.
- **Lazy data view (fast startup):** on start-up (and when switching database) the list shows only non-`Resource` nodes — resources and relationships are hidden because there are usually thousands of them. **Click a node** in the list to show its relationships and the nodes on the other end (including linked `Resource` nodes); relationships from previously clicked nodes stay visible. Filter buttons work on the revealed rows. To display every node and relationship at once, use *Load full database* (see below). New and imported items are always shown immediately.
- **Quick-add column (next to Import):** a second column at the top of the Data tab, beside the **Import** panel, offers five one-line quick-add rows:
  - `add a topic or genre you are interested in` -> adds a `Topic` (or choose `Genre` in the suggestions)
  - `add an activity you do` -> adds an `Activity`
  - `add a goal you have` -> adds a `Goal` (its `is` property is set from the text you type)
  - `add a project you are working on` -> adds a `Project` (without auto-scanning a folder)
  - `add someone you know, follow or admire` -> adds a `Person`

  Type the value and click **Add** (or press Enter) for a simple node add. Clicking or tabbing into a quick-add input opens the same **Suggested relationships** rows used by the Add node form directly below that row, listing every relationship the ontology defines for that node type (for a topic: `Question -[ABOUT]-> New Topic`, `Topic -[RELATED_TO]-> New Topic`, `New Topic -[RELATED_TO]-> Activity`, `New Topic -[HAS]-> Notes`, `Person -[INTERESTED_IN]-> New Topic`, and so on). When the other endpoint is a `Person`, the owner `Person` is pre-selected.
  - Every relationship's properties are shown, including required ones such as `strength*` (with its type/range hint), pre-filled with a small default where a choice or number is required.
  - Relationships start **unticked**. To add the node together with ticked relationships, tick them (optionally fill properties or pick another endpoint) and click **Add node with relationships** underneath the suggestions. The row's **Add** button and Enter add the node only.
  - For relationships whose two ends have the same node type, such as `Topic -[SUBTOPIC_OF]-> Topic` or `Person -[RELATED_TO]-> Person`, a **Reverse order** checkbox flips the direction between `Existing -[REL]-> New` (default) and `New -[REL]-> Existing`.
  - Suggestions close when you click **Hide** or move to another quick-add row. Quick-added nodes are added to the Data tab like any other node and are written to the active database on *Save to database*.
- **Person to Person relationships:** the ontology includes `Person -[RELATED_TO]-> Person` with an optional `type` property whose choices are `partner`, `family`, `friend`, `colleague`, `follows`, `admires` and `dislikes` (for example `Dean -[RELATED_TO {type: friend}]-> Alice`).
- **Editing data:** click a node or relationship in the list to load its current values into the form, change them and choose *Save changes*. The bold line above the form shows whether you are adding or editing, and *Cancel* returns to adding.
- **Relationships follow the node:** *Save changes* rewrites the existing node; it does not create a new one. If the node is in relationships and you change its name or labels, the program shows those relationships and asks you to confirm. It refuses a label change that would leave a relationship the ontology does not allow. To add a node that resembles an existing one, choose *Cancel* first.
- The Data tab lists every node and relationship. A row of filter buttons sits below the new-relationship fields: *All*, or one per node label from the ontology. A label shows only nodes with that label, plus every relationship they take part in, on either side. The row scrolls horizontally (scrollbar or mouse wheel) when the labels do not fit.
- The whole Data tab scrolls vertically (scrollbar on the right or mouse wheel), so long forms with many suggested relationships never hide the data list or the buttons.
- **Importing:** an **Import** panel at the very top of the Data tab (above the *Add:* form) has four rows, each with an instruction label followed by an **Import** button:
  - `download bookmarks from Firefox and select file` -> **Import** (Firefox bookmarks import, see below)
  - `Download browsing history from Edge and select file` -> **Import** (Edge browsing history import, see below)
  - `import notes, pdfs, text files and word documents` -> **Import** (notes import, see below)
  - `import Google Takeout and preview useful data` -> **Import** (Google Takeout preview, see below)

  The database is loaded automatically when the app opens (the owner `Person`'s assigned database if set, otherwise the last active database, otherwise `data/graph.db`), so the Data tab normally already has the database content. If you empty or clear the Data tab and it is empty when you import, importing loads the active database first. Nothing is written to disk until you choose *Save to database*.
  - The browsing history row (*Download browsing history from Edge and select file*) asks for an Edge browsing history CSV file with `DateTime`, `NavigatedToUrl` and `PageTitle` (column C) columns. It keeps one Resource per unique `name` (`PageTitle`, or the URL when the title is blank) with `type = browserHistory` and `lastVisited`/`url` from the most recent visit. It also creates one `Person -[INTERACTION]-> Resource` relationship for every visit row (`kind = "visit"`, `date` and full `dateTime`), stored newest-first. Re-importing replaces previous visit `INTERACTION` relationships (`kind` unset or `"visit"`) but keeps bookmark `INTERACTION`s (`kind = "bookmarked"`) and note-modification `INTERACTION`s (`kind = "modified"`).
  - The bookmarks row (*download bookmarks from Firefox and select file*) asks for a Firefox JSON bookmarks backup (Firefox *Bookmarks -> Manage Bookmarks -> Import and Backup -> Backup...*). It walks the nested bookmark folders and creates one Resource per unique bookmarked URL with `type = "bookmark"`, `name` (the bookmark title, or the URL when blank; disambiguated with a numeric suffix if two different URLs share a title), `url` and `savedDate` (the **upload date**: first import date, kept on re-import). It also creates one `Person -[INTERACTION]-> Resource` edge per bookmark entry (using the owner `Person`, or the first `Person` node in the graph when the owner is App — see **Settings tab**) with `kind = "bookmarked"`, `date` and `dateTime` from Firefox's `dateAdded` timestamp, newest-first — so a URL bookmarked twice keeps both dates on one Resource. Re-importing updates Resources in place by URL (keeping their `savedDate`) and replaces only `kind = "bookmarked"` `INTERACTION` edges, leaving browser visits (`visit`) and note modifications (`modified`) untouched.
  - The notes row (*import notes, pdfs, text files and word documents*) imports local note files (`.txt`, `.md`, `.docx`, `.pdf`) as Resources with `type = "notes"`. You can choose individual files or a folder (optionally including subfolders). Each note Resource gets `name` (the filename), `url` (the full file path), `savedDate` (the **upload date**: the date it was first imported into the graph, `YYYY-MM-DD`, kept on later re-imports) and `description` (the extracted text, up to 20,000 characters, so notes are full-text searchable). `.txt`/`.md` are read as UTF-8 (with Windows ANSI fallback), `.docx` via its document XML, and `.pdf` via `pypdf`. Re-importing matches existing `type = "notes"` resources by file path and updates them in place (keeping their relationships and IDs). If two different files share a filename, a folder prefix is added so `(name, type)` stays unique. Files whose text cannot be read (for example password-protected PDFs or scanned PDFs with no text layer) are still imported with their metadata and listed in a warning.
    - **Last-modified interaction:** note imports also create one `Person -[INTERACTION]-> Resource` edge per note (using the owner `Person`, or the first `Person` node in the graph when the owner is App — see **Settings tab**) with `kind = "modified"`, `date` (last-modified date, `YYYY-MM-DD`) and `dateTime` (last-modified timestamp). Re-importing updates this edge in place when the file's last-modified time changes rather than adding duplicates. If the graph has no `Person` node, these edges are skipped and a note in the status line says so.
    - **Optional HAS relationships:** the *Import local notes* dialog has an optional checkbox **Add HAS relationships from a Project to the imported notes** with a Project dropdown (existing `Project` nodes; populated from `graph.db` even if the Data tab has not been loaded yet). Ticking it adds a `Project -[HAS]-> Resource` edge from the chosen Project to each imported note, without duplicating edges that already exist. `Project -> Resource` `HAS` takes no properties.
  - **Google Takeout preview and Phase 1-4 import:** *import Google Takeout and preview useful data* asks for a Google Takeout ZIP archive and opens a preview window. Choose categories (grouped by import phase; Phase 1 - NotebookLM, Keep notes, Saved lists/Discover likes, Play Books - is ticked by default), optionally adjust aggregation limits (YouTube top channels and top/liked videos), and click **Preview selected (dry run)**. The report lists, for each category, the candidate new node/relationship counts, duplicates already in the graph, samples, and the approved ontology additions (Place label, VISITED/SAVED relationships, FOLLOWS, watched/liked INTERACTION kinds, Resource.type `channel`/`book`/`chat`/`searchQuery` and Question.promptType are in the ontology). Categories cover YouTube channels/top videos, Google News read stories, saved Search queries, Chrome bookmarks/history visits and Maps saved/labelled/favourite places; Fit, Play Games, Contacts, Calendar, Tasks and Play Store app usage are excluded. The preview itself is read-only.
    - **Import selected:** after preview, this button (with confirmation) imports the selected Phase 1, Phase 2, Phase 3 and/or Phase 4 categories into the Data tab (not saved to the database until *Save to database*):
      - **NotebookLM:** notebooks → `Project`; sources/artifacts → `Resource` (`article`/`pdf`, with extracted description text and best-effort URL; synthetic `notebooklm://...` URL when no real URL is found); chat prompts → `Question` with `promptType = "user"` (prompt types are `prompt`, `system` and `user` to distinguish generic prompts, system-generated questions and user-defined questions). If a chat has a model response, it becomes a `Resource` with `type = "chat"` (response text in `description`, synthetic `notebooklm://...` URL) linked `Resource -[ANSWERS]-> Question`. Linked with `Project -[HAS]-> Resource` and `Question -[ABOUT]-> Project`.
      - **Keep notes:** non-trashed notes → `Resource` with `type = "notes"`, full text in `description`, `savedDate` from creation date and `url = keep://...`; linked with `Person -[CREATED]-> Resource` (owner/first Person).
      - **Saved lists and Discover likes:** saved/liked URLs → `Resource` (`bookmark`/`article`) plus `Person -[INTERACTION]-> Resource` (`kind = "bookmarked"`, date); Discover not-interested/blocked entities are saved as `negative_preferences` in `data/settings.json` (no graph nodes).
      - **Google Play Books:** each book → `Resource` with new `type = "book"`. The `book` and `chat` choices are included in `Resource.type` in `data/ontology.json`; if importing with an older ontology that lacks them, the import adds the missing choices to `data/ontology.json` (all other ontology definitions preserved) and updates the Ontology tab automatically.
      - **YouTube (Phase 2):** top channels (default 100, ranked by recency-weighted watches over the last 365 days + 3 x likes) become `Resource` nodes with `type = "channel"`, `name`, `url` and `description`, linked with `Person -[FOLLOWS]-> Resource` (`watchCount`, `lastWatched`, `likedCount`); top/liked eligible videos (default 200) become `Resource` nodes with `type = "youTubeVideo"`, `savedDate` (first activity), `lastVisited` (last activity) and `description`, linked with `Person -[INTERACTION]-> Resource` using `kind = "watched"` and/or `kind = "liked"` with the last relevant date/dateTime. Videos with more than 10 watches and 0 likes are treated as likely ads and excluded from selection (the preview shows how many were excluded). Raw watch history is never imported, and no derived Topic nodes are created.
      - **Google News (Phase 2):** each unique read story becomes a `Resource` with `type = "article"`, `name` (story title), `url`, `savedDate` (first read date), `lastVisited` (last read date) and `description` (source and read count). Stories are linked to a single shared `Topic` named **News** with `Resource -[ABOUT]-> Topic` (`strength = 100`), reused on re-import. No derived keyword topics are created; the preview shows story counts, top sources and follow-list counts.
      - **Search queries (Phase 3):** each unique query becomes a `Resource` with `type = "searchQuery"`, `name` (the query text), `url` (the Google search URL to revisit it), `savedDate` (first search date), `lastVisited` (last search date) and `description` (number of times searched plus first/last timestamps). No Topic or Genre nodes/relationships are generated: topic/genre generation is paused for a later block across all resources.
      - **Chrome bookmarks and history (Phase 3):** Chrome bookmarks become `Resource` nodes with `type = "bookmark"`, `name`, `url` and `savedDate` (upload date), plus `Person -[INTERACTION]-> Resource` (`kind = "bookmarked"`, `date`/`dateTime` from Chrome's `ADD_DATE`). Chrome history becomes one `Resource` per URL with `type = "browserHistory"`, `name`, `url` and `lastVisited`, plus one `Person -[INTERACTION]-> Resource` (`kind = "visit"`, `date`/`dateTime`) per visit. Duplicate URLs are skipped by type against existing Firefox bookmarks (`bookmark`) and Edge history (`browserHistory`), and against earlier imports of the same Chrome data; no Topic/Genre nodes are generated.
      - **Maps places (Phase 4):** labelled places from Maps, favourite places, and local followed places become `Place` nodes (`name`, plus `address`, `category` and `url` when present) linked with `Person -[SAVED]-> Place`. Duplicate Place names in the graph are skipped; re-importing is idempotent. Maps My Activity visited places remain excluded by choice 5B, so no `VISITED` edges are created from Maps activity (the `Person -[VISITED]-> Place` relationship with `count`/`first`/`last` is available in the ontology).
      - If importing with an older ontology that lacks them, the YouTube import adds the `channel` `Resource.type` choice, `Person -[FOLLOWS]-> Resource` relationship and `watched`/`liked` `INTERACTION.kind` choices to `data/ontology.json` (and removes a legacy `Channel` node label); the Search import adds the `searchQuery` Resource.type choice; the Maps import adds the `Place` label and `VISITED`/`SAVED` relationships. The current ontology already includes them. Existing database nodes with the legacy `Channel` label are migrated on load to `Resource` nodes with `type = "channel"`, preserving their IDs and `FOLLOWS` relationships; save to persist the migration.
    - Re-importing the same archive skips already-imported items (idempotent). All listed Takeout categories (Phases 1–4) are importable.
- **Project folders:** `Project` has an optional `folder` property for a local folder path (surrounding quotes from *Copy as path* are handled). When you **add a Project node** with `folder` filled in, all `.txt`, `.md`, `.docx` and `.pdf` files in that folder (including subfolders) are immediately imported into the Data tab as `type = "notes"` Resources using the same rules as *Import notes*, and the new `Project` is automatically linked to them with `HAS` relationships (`Project -[HAS]-> Resource`). Notes and relationships are not saved to `graph.db` until you choose *Save to database*. This runs when adding the node (not when editing an existing node); to re-scan a project's folder later, use the notes **Import** button at the top (tick the HAS option in the dialog to link to that Project).
- **Database auto-load and active database:**
  - When the app opens, the database loads into the Data tab automatically: the current owner's assigned database if one is set (and exists), otherwise the last active database (if it exists), otherwise `data/graph.db`. The list starts in the lazy view (non-`Resource` nodes only); click a node to reveal its relationships and linked resources.
  - The active database is shown at the bottom right of the Data tab (*Active database: ...*) and at the top of the Settings tab. *Save to database*, *Load full database*, imports and the project dropdown all read and write this active database, not necessarily `data/graph.db`.
- **Settings tab (owner / primary user and databases):** choose who is treated as you in relationships and which database belongs to them.
  - **Set an existing Person as owner (primary user):** pick a `Person` from the dropdown and click *Set as owner*. The dropdown lists `Person` nodes from the Data tab plus known databases (assigned databases, the active database and `data/graph.db`). If the owner has an assigned database, switching to them switches the active database and loads it into the Data tab. If they have no assigned database, the current database is kept.
  - **Create a new Person and set them as owner at the same time:** fill in the `Person` fields (`name` required; `email`, `phone`, `address` optional) and click *Create Person and set as owner*. This adds the `Person` node to the Data tab and immediately makes them the owner (the current database is kept). Duplicate names are refused (pick them from the existing-Person dropdown instead). Like other Data tab additions, the new node is written to the active database when you click *Save to database* — and you can then assign that database to them below.
  - **Set owner to App (default):** switches to the App owner (also switches to App's assigned database if one was set, otherwise keeps the current database).
  - **Database assigned to current owner:** enter or *Browse...* for a `.db` file and click *Assign to owner*. This saves the assignment to `data/settings.json` immediately and switches the active database to it (creating an empty working set ready for *Save to database* if the file does not exist yet). *Clear assignment* removes the assignment so switching to this owner keeps whatever database is active. If you cancel the unsaved-changes prompt during a switch, neither the owner nor the database changes. Renaming the owner `Person` in the Data tab also moves their database assignment to the new name.
  - **Load a database from Settings (optional):** in the *Load a database from Settings* box, enter or *Browse...* for a database file and click *Load database*. This works for any owner, whether or not they have an assigned database. It loads that database into the Data tab (in the lazy view: non-`Resource` nodes first, click a node to show its relationships) without changing the owner or any owner's database assignment (and becomes the last active database loaded next time you start the app if the owner has no assigned database). Missing or non-SQLite files show an error dialog and status message without changing the current data.
  - **Unsaved changes on switching:** whenever a database switch (from assigning, owner switching or optional loading) would discard unsaved Data tab edits or unsaved form entries, you are asked to confirm first.
  - **What the owner affects:** when a `Person` is the owner, that Person is used as the source `Person` in every automatically created relationship (`INTERACTION` edges with `kind = "visit"` from Edge browsing history and Chrome Takeout history, `kind = "bookmarked"` from Firefox bookmarks and Chrome Takeout bookmarks, and `kind = "modified"` from note last-modified timestamps and project-folder note imports). When the owner is App, automatic relationships use the first `Person` node in the graph (or are skipped with a status note if there is no `Person`). The owner `Person` is also placed first and pre-selected for `Person` endpoints in suggested relationships (when adding a node with relationships) and in new relationship forms, without overwriting a choice you have already made.
  - **Persistence:** the owner choice and database assignments are saved immediately to `data/settings.json` (you do not need *Save to database*) and reloaded at start-up. Renaming the owner `Person` in the Data tab updates the saved owner name and assigned database key automatically.
- **Saving data:** *Save to database* writes the complete Data tab content (including resources and relationships hidden by the lazy view) to the active database, replacing its previous content. *Load full database* reloads the active database and lists every node and relationship at once: it first shows a performance warning (thousands of rows can take a few seconds to display) and then asks you to confirm before loading; cancelling leaves the current Data tab unchanged.
- **Data checks:** saving is refused if a node uses a label the ontology does not define, a required property is empty, a value does not fit its type or range, a node's required-property identity conflicts with another node of the same label (one required property must be unique; two required properties must be unique as a pair), or a relationship joins two labels the ontology does not allow. When a node has several labels (for example `Activity` + `Topic`), a relationship is accepted if its properties fit any ontology relationship definition for those labels.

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

When the window is closed, the program checks for unsaved changes and asks before closing if anything would be lost. Choose *Yes* to close and lose the changes, or *No* to go back.

- *Ontology tab:* the text differs from what was last loaded or saved with *Save*. *Apply* and *Reset to defaults* do not count as saving.
- *Data tab:* the nodes or relationships differ from what was last loaded from or saved to the database, or a form holds typed values that have not been added with *Add node*, *Add relationship* or *Save changes*.

## Changing a property type

The type of a property is kept in the ontology, not in the database, so it can disagree with data that was saved earlier.

- Old values saved as plain text are converted when they are loaded, if the text fits the new type.
- A value that does not fit its type is kept as it is, and *Save to database* is refused until you correct it. The message names the item, the property and the value.
- To correct one, click the item in the Data tab, fix the value and choose *Save changes*. The Ontology tab gives the same warning when you apply a change that existing data does not fit.

## License

MIT + NO CLAUDE License (MITNC-1.0), see [LICENSE](LICENSE).
