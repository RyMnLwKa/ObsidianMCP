import asyncio

import websockets as ws
import signal
from websockets.exceptions import ConnectionClosed, ConnectionClosedError
import anyio
from pydantic import ValidationError
import sys

from mcp.server import MCPServer
from mcp.server.stdio import stdio_server
import mcp_types as types
from mcp.shared.message import SessionMessage

from pathlib import Path
from dataclasses import dataclass, field
import os
import re
import io
import base64
from typing import Optional

try:
    from PIL import Image
    _PIL_AVAILABLE = True
except ImportError:
    _PIL_AVAILABLE = False

from config import (
    MCP_TRANSPORT as TRANSPORT,
    OBSIDIAN_VAULT,
    ALLOWED_EXTENSIONS,
    MAX_FILE_CHARS,
    IGNORE_DIRS,
    MAX_IMAGE_DIMENSION,
    JPEG_QUALITY,
    MAX_SINGLE_IMAGE_BYTES,
    MAX_TOTAL_EMBED_BYTES,
    IMAGE_MIME_TYPES,
    IMAGE_SUFFIXES,
    WS_HOST,
    WS_PORT,
    SEARCH_CONTEXT_BEFORE,
    SEARCH_CONTEXT_AFTER,
    SEARCH_MAX_CONTEXTS_PER_FILE,
    SEARCH_MAX_FILES_IN_OUTPUT,
)

mcp = MCPServer("ObsidianReader")
server = mcp._lowlevel_server

@dataclass
class FileEntity:
    name: str
    path: Path
    st_mtime_ns: int
    size: int
    content: str
    lower: str
    #embedding: Optional[list[float]] = None   # слот под будущий семантик сёрч

@dataclass(eq=False)
class DirNode:
    name: str
    path: Path
    dirs: dict[str, "DirNode"] = field(default_factory=dict)
    files: dict[str, FileEntity] = field(default_factory=dict)

_index: DirNode = DirNode(OBSIDIAN_VAULT.name, OBSIDIAN_VAULT) #root
_image_index: dict[str, Path] = {}
_index_ready: bool = False

def _resolve_safe(path: str, must_exist: bool = True) -> Path:
    full_path = (OBSIDIAN_VAULT / path).resolve() if path else OBSIDIAN_VAULT

    if not full_path.is_relative_to(OBSIDIAN_VAULT):
        raise ValueError(f"Access denied: '{path}' is outside vault")

    if must_exist and not full_path.exists():
        raise ValueError(f"Path does not exist: '{path}'")

    return full_path

def _is_ignored(path: Path) -> bool:
    return any(part in IGNORE_DIRS for part in path.parts)


def _put_new_dir(root: Path):
    _get_node(root, create=True)
    for path in root.rglob("*"):  # os.walk может быть оптимальнее (rglob отдает файлы и проверки уже постфактум)
        path_parts = path.relative_to(OBSIDIAN_VAULT).parts
        if any(part in IGNORE_DIRS for part in path_parts):
            continue
        if path.is_dir():
            _get_node(path, create=True)
            continue
        suffix = path.suffix.lower()
        if suffix in IMAGE_SUFFIXES:
            _image_index.setdefault(path.stem.lower(), path)
        elif suffix in ALLOWED_EXTENSIONS:
            try:
                _get_cached_data(path)
            except Exception as e:
                print(f"skip {path}: {e}", file=sys.stderr)


def _match_folders(full_path: Path, folder_names: list[str]):
    if not _index_ready:
        return
    node = _get_node(full_path, create=True)
    for name in folder_names:
        if name not in node.dirs:
            _put_new_dir(full_path / name)

    outdated = [n for n in node.dirs if n not in folder_names]
    for name in outdated:
        node.dirs.pop(name)


def _match_files(full_path: Path, file_names: list[str]):
    if not _index_ready:
        return
    node = _get_node(full_path, create=True)
    for name in file_names:
        if name not in node.files:
            try:
                _get_cached_data(full_path / name)
            except Exception:
                pass

    outdated = [n for n in node.files if not (full_path / n).is_file()]
    for name in outdated:
        node.files.pop(name)

@mcp.tool()
def list_files(path: str = "") -> str:
    """
    List all files in a directory.

    Args:
        path: Path inside vault (optional, empty = root)

    Examples:
        obsidian://vault/list/files/          → all files in root
        obsidian://vault/list/files/Projects  → files in Projects
    """
    full_path = _resolve_safe(path)

    if not full_path.is_dir():
        raise ValueError(f"Not a directory: '{path}'")

    with os.scandir(full_path) as files:
        files = [file.name for file in files if file.is_file() and file.name.endswith(ALLOWED_EXTENSIONS)]

    _match_files(full_path, files) #перед проверкой if not files, чтобы проверить outdated

    if not files:
        return f"No files found in '{path or 'root'}'"
    return f"Files in '{path or 'root'}': ({len(files)} total)\n" + "\n".join(sorted(files))

@mcp.tool()
def list_folders(path: str = "") -> str:
    """
    List all folders in a directory.

    Args:
        path: Path inside vault (optional, empty = root)

    Examples:
        obsidian://vault/list/folders/       → all folders in root
        obsidian://vault/list/folders/Notes  → folders in Notes
    """

    full_path = _resolve_safe(path)

    if not full_path.is_dir():
        raise ValueError(f"Not a directory: '{path}'")

    folders = []
    with os.scandir(full_path) as dirs:
        for d in dirs:
            if d.name in IGNORE_DIRS:
                continue
            try:
                if d.is_dir():
                    folders.append(d.name)
            except OSError as e:
                print(f"skip {d.path}: {e}", file=sys.stderr)  # stdout занят

    _match_folders(full_path, folders) #перед проверкой if not files, чтобы проверить outdated

    if not folders:
        return f"No folders found in '{path or 'root'}'"
    return f"Folders in '{path or 'root'}': ({len(folders)} total)\n" + "\n".join(sorted(folders))

def _get_cached_data(filepath: Path) -> FileEntity:
    stats = filepath.stat()
    node = _get_node(filepath.parent, create=True)
    cached_data = node.files.get(filepath.name)
    if not cached_data or cached_data.st_mtime_ns != stats.st_mtime_ns or cached_data.size != stats.st_size:
        content = filepath.read_text(encoding="utf-8")
        cached_data = node.files[filepath.name] = FileEntity(filepath.name, filepath, stats.st_mtime_ns, stats.st_size, content, content.lower())
    return cached_data

def _get_node(path: Path, create: bool = False) -> Optional[DirNode]:
    cur_node = _index
    for part in path.relative_to(OBSIDIAN_VAULT).parts:
        child = cur_node.dirs.get(part)
        if child is None:
            if not create:
                return None
            child = cur_node.dirs[part] = DirNode(part, cur_node.path / part)
        cur_node = child
    return cur_node

def _iter_files(node: DirNode):
    yield from node.files.values()
    for d in node.dirs.values():
        yield from _iter_files(d)

def _require_index():
    if not _index_ready:
        raise ValueError("Index is not built. Call tool 'build_index' first.")

def _files_in(root: Path) -> list[FileEntity]:
    node = _get_node(root)
    if node is None:
        return []
    entities = []
    for old in list(_iter_files(node)):
        try:
            entities.append(_get_cached_data(old.path))
        except Exception:
            parent_node = _get_node(old.path.parent)
            if parent_node:
                parent_node.files.pop(old.name, None)
    return entities

def _prune_hierarchy(node: DirNode, seen_files: set[Path], seen_dirs: set[Path]):
    for name in [n for n, f in node.files.items() if f.path not in seen_files]:
        del node.files[name]
    for name in [n for n, d in node.dirs.items() if d.path not in seen_dirs]:
        del node.dirs[name]
    for d in node.dirs.values():
        _prune_hierarchy(d, seen_files, seen_dirs)

@mcp.tool()
def build_index() -> str:
    """
    Build (or refresh) the in-memory hierarchical index of the vault: a tree of folders,
    each holding its files (name, path, modification time, size, text) for every
    .md/.txt/.json file, plus a map of image paths.

    IMPORTANT: call this tool once at the start of a session, before the first use of
    search_text or file_structure_extract. They work from the index and do not scan
    the disk. Call it again if files or folders were created outside this server
    (e.g. in Obsidian). Edits and deletions of already indexed files are picked up
    automatically.
    """
    global _index_ready
    seen_files: set[Path] = set()
    seen_dirs: set[Path] = set()
    skipped = 0
    _image_index.clear()

    for dirpath, dirnames, filenames in os.walk(OBSIDIAN_VAULT):
        dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS]
        _get_node(Path(dirpath), create=True)
        seen_dirs.add(Path(dirpath))
        for name in filenames:
            p = Path(dirpath) / name
            suffix = p.suffix.lower()
            if suffix in IMAGE_SUFFIXES:
                _image_index.setdefault(p.stem.lower(), p)
                continue
            if suffix not in ALLOWED_EXTENSIONS:
                continue
            try:
                _get_cached_data(p)
                seen_files.add(p)
            except Exception as e:
                skipped += 1
                print(f"skip {p}: {e}", file=sys.stderr)  # stdout занят

    _prune_hierarchy(_index, seen_files, seen_dirs)

    _index_ready = True
    return (f"Index built: {len(seen_files)} files in {len(seen_dirs)} folders, {len(_image_index)} images"
            + (f", {skipped} skipped" if skipped else ""))

@mcp.tool()
def search_text(keytext : str, folder: str = "") -> str:
    """
    Search for text in all files within a folder (recursively).

    Args:
        keytext: Text to search for
        folder: Folder to search in (optional, empty = root)

    Returns:
        List of files containing the text with context
    """

    fixed_keytext = keytext.strip().lower()

    if not fixed_keytext:
        return "Please provide text to search for."

    full_path = _resolve_safe(folder)

    if not full_path.is_dir():
        return f"Not a directory: '{folder or 'root'}'"

    if _is_ignored(full_path.relative_to(OBSIDIAN_VAULT)):
        return f"Folder '{folder}' is in the ignore list"

    _require_index()
    files = _files_in(full_path)

    results = []
    total_files = len(files)

    for file in files:

        file_path, content, lower = file.path, file.content, file.lower

        if fixed_keytext in lower:
            contexts = []
            pos = 0
            counts = lower.count(fixed_keytext)
            if not counts:
                continue

            while True:
                index = lower.find(fixed_keytext, pos)
                if index == -1:
                    break
                start = max(0, index - SEARCH_CONTEXT_BEFORE)
                end = min(len(content), index + SEARCH_CONTEXT_AFTER + len(fixed_keytext))
                context = content[start:end].replace('\n', ' ').strip()
                contexts.append(context)

                pos = index + 1

                if len(contexts) >= SEARCH_MAX_CONTEXTS_PER_FILE:
                    break

            results.append({
                "path": file_path.relative_to(OBSIDIAN_VAULT).as_posix(),
                "occurrences" : counts,
                "contexts": contexts
            })

    if not results:
        return f"Text '{keytext}' not found in '{folder or 'root'}'. Checked {total_files} files."

    sorted_results = sorted(results, key = lambda obj: obj['occurrences'], reverse = True)

    output = [
        f"Found '{keytext}' in {len(sorted_results)} files",
        f"In folder: '{folder or 'root'}'",
        f"Checked: {total_files} files",
        "",
    ]

    for i, res in enumerate(sorted_results[:SEARCH_MAX_FILES_IN_OUTPUT], 1):
        output.append(f"{i}. {res['path']}")
        output.append(f"   Occurrences: {res['occurrences']}")
        for ctx in res["contexts"]:
            output.append(f"   ...{ctx}...")
        if res["occurrences"] > SEARCH_MAX_CONTEXTS_PER_FILE:
            output.append(f"   (showing {SEARCH_MAX_CONTEXTS_PER_FILE} of {res['occurrences']} occurrences)")
        output.append("")

    if len(sorted_results) > SEARCH_MAX_FILES_IN_OUTPUT:
        output.append(f"... and {len(sorted_results) - SEARCH_MAX_FILES_IN_OUTPUT} more files")

    return "\n".join(output)


@mcp.tool()
def write_file(filepath: str, content: str, mode: str = "w") -> str:
    """
    Write content to a file in the Obsidian vault.

    Args:
        filepath: Path to the file (e.g., "notes.md" or "Projects/report.md")
        content: Content to write to the file
        mode: Write mode - "w" for overwrite, "a" for append (default: "w")

    Returns:
        Success message or error
    """
    full_path = _resolve_safe(filepath, must_exist=False)

    if _is_ignored(full_path.relative_to(OBSIDIAN_VAULT)):
        return f"File '{filepath}' is in the ignore list"

    if not full_path.suffix:
        full_path = full_path.with_suffix(".md")

    if full_path.suffix.lower() not in ALLOWED_EXTENSIONS:
        return f"Unsupported file type: '{full_path.suffix}'. Allowed: {', '.join(ALLOWED_EXTENSIONS)}"

    if mode not in ["w", "a"]:
        return f"Invalid mode: '{mode}'. Use 'w' for overwrite or 'a' for append"

    original_length = len(content)

    if len(content) > MAX_FILE_CHARS:
        content = content[:MAX_FILE_CHARS] + f"\n\n... [truncated, {original_length} chars total]"

    try:
        with open(full_path, mode, encoding="utf-8") as f:
            f.write(content)
    except Exception as e:
        return f"Error writing file '{filepath}': {e}"

    try:
        _get_cached_data(full_path)   # словарь сразу видит новый/изменённый файл
    except Exception:
        pass

    chars_written = len(content)
    message = f"File '{full_path.name}' written successfully. ({chars_written} chars)"

    if original_length > MAX_FILE_CHARS:
        message += f" (original was {original_length} chars, truncated to {MAX_FILE_CHARS})"

    return message

def _resolve_image_path(img_ref: str, base_path: Path) -> Optional[Path]:

    candidates = (OBSIDIAN_VAULT / img_ref,
                  OBSIDIAN_VAULT / Path(img_ref).name,
                  base_path / img_ref,
                 #or another way (e.g. declare a global variable in config.py like IMAGE_VAULT
                  )

    for candidate in candidates:
        candidate = candidate.resolve()
        if candidate.is_relative_to(OBSIDIAN_VAULT) and candidate.is_file():
            return candidate

    path = _image_index.get(Path(img_ref).stem.lower())
    if path and path.is_file():
        return path

    return None


def _compress_image_bytes(img_data: bytes, suffix: str) -> tuple[bytes, str]:

    original_mime = IMAGE_MIME_TYPES.get(suffix, 'application/octet-stream')

    if suffix == '.svg' or not _PIL_AVAILABLE:
        return img_data, original_mime

    try:
        img = Image.open(io.BytesIO(img_data))

        w, h = img.size
        if max(w, h) > MAX_IMAGE_DIMENSION:
            scale = MAX_IMAGE_DIMENSION / max(w, h)
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)

        if suffix == '.gif' and getattr(img, "is_animated", False):
            return img_data, original_mime

        buf = io.BytesIO()
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            img = img.convert("RGBA")
            img.save(buf, format="PNG", optimize=True)
            return buf.getvalue(), "image/png"
        else:
            img = img.convert("RGB")
            img.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
            return buf.getvalue(), "image/jpeg"

    except Exception:
        return img_data, original_mime


def _split_content_with_images(content: str, base_path: Path) -> list["types.ContentBlock"]:

    pattern = re.compile(r'!\[\[([^\]]+)\]\]')
    blocks: list[types.ContentBlock] = []
    total_embedded_bytes = 0
    last_end = 0

    for match in pattern.finditer(content):
        if match.start() > last_end:
            text_chunk = content[last_end:match.start()]
            if text_chunk:
                blocks.append(types.TextContent(type="text", text=text_chunk))

        img_ref = match.group(1).strip()
        full_path = _resolve_image_path(img_ref, base_path)

        if not full_path:
            blocks.append(types.TextContent(type="text", text=match.group(0)))
            last_end = match.end()
            continue

        try:
            with open(full_path, "rb") as f:
                raw_data = f.read()

            suffix = full_path.suffix.lower()
            img_data, mime = _compress_image_bytes(raw_data, suffix)

            original_wikilink = match.group(0)  # исходник типа ![[filename.png]]

            if len(img_data) > MAX_SINGLE_IMAGE_BYTES:
                blocks.append(types.TextContent(
                    type="text",
                    text=f"[Image {original_wikilink} skipped: too large to embed ({len(img_data) // 1024} KB)]"
                ))
            elif total_embedded_bytes + len(img_data) > MAX_TOTAL_EMBED_BYTES:
                blocks.append(types.TextContent(
                    type="text",
                    text=f"[Image {original_wikilink} skipped: embed budget exceeded for this file]"
                ))
            else:
                total_embedded_bytes += len(img_data)
                base64_data = base64.b64encode(img_data).decode('utf-8')
                blocks.append(types.TextContent(type="text", text=f"{original_wikilink} (shown below):"))
                blocks.append(types.ImageContent(type="image", data=base64_data, mime_type=mime)) #mimeType

        except Exception:
            blocks.append(types.TextContent(type="text", text=match.group(0)))

        last_end = match.end()

    if last_end < len(content):
        tail = content[last_end:]
        if tail:
            blocks.append(types.TextContent(type="text", text=tail))

    if not blocks:
        blocks.append(types.TextContent(type="text", text=content))

    return blocks


@mcp.tool()
def read_file(filepath: str, embed_images: bool = False):
    """
    Read a file from Obsidian vault.

    Args:
        filepath: Path to file (e.g., "notes.md" or "Projects/report.md")
        embed_images: If True, resolve Obsidian ![[image]] links and return
            them as real image content blocks (so the model can actually
            see them), interleaved with the surrounding text.

    Examples:
        obsidian://vault/file/notes.md
        obsidian://vault/file/Projects/report.md

    Returns:
        str when embed_images is False (or file has no images / isn't markdown).
        list[ContentBlock] (text + image blocks) when embed_images is True
        and images were found.
    """

    full_path = _resolve_safe(filepath)

    if _is_ignored(full_path.relative_to(OBSIDIAN_VAULT)):
        return f"File '{filepath}' is in the ignore list"

    if not full_path.is_file():
        raise ValueError(f"Not a file: '{filepath}'")

    if full_path.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported file type: '{filepath}'. Allowed: {', '.join(ALLOWED_EXTENSIONS)}")

    try:
        content = _get_cached_data(full_path).content
    except Exception as e:
        raise ValueError(f"Error reading file '{filepath}': {e}")

    original_len = len(content)
    if original_len > MAX_FILE_CHARS:
        content = content[:MAX_FILE_CHARS] + f"\n\n... [truncated, {original_len} chars total]"

    if embed_images and full_path.suffix.lower() == '.md':
        blocks = _split_content_with_images(content, full_path.parent)

        if len(blocks) == 1 and isinstance(blocks[0], types.TextContent):
            return blocks[0].content
        return blocks

    return content


@mcp.prompt()
def file_structure_extract(filename: str, max_headers: int | None = None) -> str:
    """
    Extract hierarchical header tree from a Markdown file without content.
    Accepts a file name (searched anywhere in the vault) or a path inside the vault.

    Args:
        filename: File name ("article") or path ("Projects/article.md"), extension optional.
        max_headers: Maximum number of headers to extract.

    Returns:
        Tree representation of document headers with indentation.
    """
    try:
        root = OBSIDIAN_VAULT

        if not root.exists():
            return f"Directory '{root}' does not exist"

        name = filename.replace('\\', '/').strip('/')
        found_path = None

        if '/' in name:
            candidate = _resolve_safe(name, must_exist=False)
            candidates = ([candidate] if candidate.suffix.lower() in ALLOWED_EXTENSIONS
                          else [candidate.with_name(candidate.name + ext) for ext in ALLOWED_EXTENSIONS])
            found_path = next((c for c in candidates if c.is_file()), None)
        else:

            def _compare_name(p: Path):
                return name.lower() in (p.stem.lower(), p.name.lower())

            _require_index()

            for file in _iter_files(_index):
                if _compare_name(file.path) and file.path.is_file():
                    found_path = file.path
                    break

        if not found_path:
            return f"File '{filename}' not found in index (if it is new, call build_index)"

        try:
            content = _get_cached_data(found_path).content
        except Exception:
            return f"File '{filename}' cannot be read"

        headers = []
        for line in content.splitlines():
            match = re.match(r'^(#{1,6})\s+(.+)$', line.strip())
            if match:
                headers.append({'level': len(match.group(1)), 'title': match.group(2).strip()})

                if max_headers and len(headers) >= max_headers:
                    break

        result = f"Document Structure: {found_path.name}\n"
        for header in headers:
            indent = "  " * (header['level'] - 1)
            result += f"{indent}# {header['title']}\n"

        return result

    except ValueError as e:
        return f"Error: {e}"


async def ws_handler(websocket):
    read_send, read_recv = anyio.create_memory_object_stream(256)  # websocket --(ws_reader)--> read_send  ==stream==> read_recv (скрыто read_recv.receive() внутри run()) --> server.run() читает отсюда ()
    write_send, write_recv = anyio.create_memory_object_stream(256)  #server.run() пишет сюда --> write_send (скрыто write_send.send() внутри run()) ==stream==> write_recv --(ws_writer)--> websocket

    async def ws_reader():
        try:
            async for raw in websocket:
                try:
                    msg = types.jsonrpc_message_adapter.validate_json(raw, by_name=False)
                except ValidationError as exc:
                    await read_send.send(exc)
                    continue
                session_message = SessionMessage(msg)
                await read_send.send(session_message)
        except ConnectionClosedError:
            pass
        finally:
            await read_send.aclose()

    async def ws_writer():
        try:
            async for session_message in write_recv:  # SessionMessage.message
                raw = session_message.message.model_dump_json(by_alias=True, exclude_none=True)
                await websocket.send(raw)
        except ConnectionClosed:
            pass

    async with asyncio.TaskGroup() as tg:
        tg.create_task(ws_reader())
        tg.create_task(ws_writer())

        await server.run(
            read_recv,
            write_send,
            server.create_initialization_options(),
        )

        #tg.cancel_scope.cancel()  при anyio

async def run_stdio():
    async with stdio_server() as (reader, writer):
        await server.run(
            reader,
            writer,
            server.create_initialization_options(),
        )

async def run_websocket():
    state = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGINT, state.set)
    loop.add_signal_handler(signal.SIGTERM, state.set)
    async with ws.serve(ws_handler, WS_HOST, WS_PORT): #8765
        await state.wait()  #server.wait_closed  #await asyncio.Future()
        #await server.close(close_connections=False)

"""
async def main():
    async with asyncio.TaskGroup() as tg:
        tg.create_task(run_websocket())
        tg.create_task(run_stdio())
"""

async def main():
    tasks = []
    #if TRANSPORT in ("ws", "both"):
    #    tasks.append(asyncio.create_task(run_websocket())) #gather по умолчанию не отменяет остальные корутины при падении одной, если явно не передать return_exceptions=True и не обработать это вручную
    if TRANSPORT == "stdio": # in ("stdio", "both")
        tasks.append(asyncio.create_task(run_stdio()))  #TaskGroup если одна из тасок упадёт с исключением — вторая будет отменена, и TaskGroup перевыкинет исключение наруж
    elif TRANSPORT == "ws":
        tasks.append(asyncio.create_task(run_websocket()))
    else:
        raise ValueError(f"Unknown MCP_TRANSPORT: {TRANSPORT!r}")
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    #mcp.run(transport = "stdio")
    asyncio.run(main())