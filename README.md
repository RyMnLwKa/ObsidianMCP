# Obsidian MCP Server

MCP server for reading and writing files in an Obsidian vault. Supports two transports: **stdio** (the client launches the server as a subprocess) and **websocket** (the server runs separately, the client connects via `ws://`).

## Features

### Tools

| Tool | Description |
|---|---|
| `build_index()` | Builds (or refreshes) the in-memory hierarchical index of the vault. **Call it once at the start of a session**, before `search_text` and `file_structure_extract` |
| `list_files(path="")` | List files in a directory (`.md`, `.txt`, `.json`). Reads the disk directly, does not need the index |
| `list_folders(path="")` | List subfolders in a directory (ignoring `IGNORE_DIRS`). Reads the disk directly, does not need the index |
| `search_text(keytext, folder="")` | Recursive text search over the index with context and sorting by number of occurrences. Requires `build_index` |
| `write_file(filepath, content, mode="w")` | Write/append to a file (`w` — overwrite, `a` — append). The written file is added to the index immediately |
| `read_file(filepath, embed_images=False)` | Read a file. When `embed_images=True`, resolves Obsidian links `![[image.png]]` and returns images as `ImageContent` blocks (base64), with resizing and a size budget. Does not need the index |

### Prompts

| Prompt | Description |
|---|---|
| `file_structure_extract(filename, max_headers=None)` | Extracts the header tree from a Markdown file. Accepts a file name (looked up in the index) or a path inside the vault (`Folder/note.md`, extension optional). A bare name requires `build_index` |

### Index

- The vault is cached in memory as a tree: `DirNode` (folder with `dirs` and `files`) holding `FileEntry` objects (name, path, mtime, size, text, lowercased text, reserved `embedding` slot)
- `build_index` is the only tool that walks the whole disk (`os.walk`, ignored folders are not entered). It fills the tree, builds the image map `_image_index` (stem → path) and prunes entries that no longer exist
- Cache invalidation is by modification time and size: a file is re-read only when one of them changed. Edits and deletions of already indexed files are picked up automatically on each search
- Files and folders **created outside the server** (e.g. in Obsidian) appear only after `build_index` is called again. Files written via `write_file` are indexed immediately
- The index lives in server memory only: it is lost on restart, and with stdio every client launch starts a new server process, so `build_index` has to be called again

### Image handling

- Supported formats (see `IMAGE_MIME_TYPES`): `.png`, `.jpg`, `.jpeg`, `.gif`, `.bmp`, `.svg`, `.webp`, `.tiff`, `.ico`
- Resize of the longer side down to `MAX_IMAGE_DIMENSION` = **1280 px** (if `Pillow` is installed)
- Conversion to JPEG (`JPEG_QUALITY` = 70) or PNG (when transparency is present)
- Limits: `MAX_SINGLE_IMAGE_BYTES` = **400 KB** per image, `MAX_TOTAL_EMBED_BYTES` = **1.5 MB** per single `read_file` call
- Links `![[...]]` are resolved in order: direct path → file name in the vault root → relative to the current file → lookup by stem in `_image_index` (filled by `build_index`). Paths are normalized with `resolve()` and must stay inside the vault
- SVG and animated GIFs are returned as-is (no resizing)

### Text search

- Searches the cached lowercased text of the files in the index
- Context window: `SEARCH_CONTEXT_BEFORE` = 75 characters before and `SEARCH_CONTEXT_AFTER` = 125 characters after the match
- At most `SEARCH_MAX_CONTEXTS_PER_FILE` = 15 fragments per file, and all collected fragments are shown
- The final report contains no more than `SEARCH_MAX_FILES_IN_OUTPUT` = 20 files (top by number of occurrences), with paths relative to the vault
- The total occurrence count is reported accurately even if fragments are truncated: `counts = lower.count(fixed_keytext)` is computed before the loop

### Security

- All paths are validated through `_resolve_safe` — escaping `OBSIDIAN_VAULT` is forbidden (`Path.is_relative_to`)
- Ignored directories: `IGNORE_DIRS` (by default `.git`, `__pycache__`, `venv`, `.venv`, `.idea`), checked on the path relative to the vault
- Size limit on files read/written: `MAX_FILE_CHARS` = **500 000** characters

## Running

### WebSocket server

```bash
export OBSIDIAN_VAULT_PATH="/path/to/vault"
export MCP_TRANSPORT=ws
python3 server.py
```

Listens on `ws://MCP_WS_HOST:MCP_WS_PORT` (default `ws://localhost:8765`). Shuts down gracefully on `SIGINT` / `SIGTERM` via `loop.add_signal_handler`. The index persists between client connections for as long as the server is running.

### stdio server

```bash
export OBSIDIAN_VAULT_PATH="/path/to/vault"
export MCP_TRANSPORT=stdio
python3 server.py
```

In this mode the server communicates with the client over stdin/stdout. It is usually not started manually, but by the client as a subprocess. For example, from Claude Desktop.

### First call

After connecting, call `build_index` once, then use methods.