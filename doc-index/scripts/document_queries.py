"""Named read queries stored in the local index, independently of export destinations."""
from __future__ import annotations

import hashlib
import json
import os
import stat

if __package__:
    from . import doc_index as core
else:
    import doc_index as core

COMMANDS = ("registry", "search", "list", "stats", "quality")
_TRANSIENT = {"root", "command", "save_query", "json", "export", "output", "query"}


def _path(root, name):
    if not isinstance(name, str) or not name.strip() or len(name) > 100 or not name.isprintable():
        raise core.DocIndexError("Expected a query name of 1..100 printable characters", 2)
    digest = hashlib.sha256(name.encode()).hexdigest()
    return root / core.STATE_DIR_NAME / f"query-{digest}.json"


def _check(path, *, directory=False):
    info = path.lstat()
    correct = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not correct or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise core.DocIndexError("Invalid or redirected saved query path", 3)


def _arguments(args):
    # Reuse the normal command parser on replay for dates, decimals, enums and bounds.
    if args.command not in COMMANDS or getattr(args, "synonyms", None) is not None:
        raise core.DocIndexError("Saved queries cannot use an external synonyms file", 2)
    tokens = [args.command]
    for key, value in vars(args).items():
        if key in _TRANSIENT or value is None or value is False:
            continue
        option = "--type" if key == "document_type" else "--" + key.replace("_", "-")
        if value is True:
            tokens.append(option)
        else:
            for item in value if isinstance(value, list) else [value]:
                tokens.append(f"{option}={item}")
    if args.command == "search":
        tokens.extend(("--", args.query))
    return tokens


def save(root, args):
    path = _path(root, args.save_query)
    _check(path.parent, directory=True)
    data = {"name": args.save_query, "arguments": _arguments(args)}
    with core.index_lock(path.parent):
        try:
            with path.open("x", encoding="utf-8") as stream:
                stream.write(core.json_dump(data) + "\n")
        except FileExistsError as exc:
            raise core.DocIndexError("Query name already exists. Choose a new name.", 2) from exc
        except OSError as exc:
            raise core.DocIndexError(f"Cannot save query: {exc}", 3) from exc


def _read(root, path):
    try:
        _check(path.parent, directory=True)
        _check(path)
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise core.DocIndexError("Saved query not found", 4) from exc
    except (OSError, ValueError) as exc:
        raise core.DocIndexError("Cannot read saved query", 3) from exc
    if not isinstance(data, dict) or _path(root, data.get("name")) != path:
        raise core.DocIndexError("Invalid saved query name", 3)
    tokens = data.get("arguments")
    if (not isinstance(tokens, list) or not tokens or tokens[0] not in COMMANDS
            or not all(isinstance(t, str) for t in tokens)):
        raise core.DocIndexError("Invalid saved query arguments", 3)
    return data


def inventory(root):
    state = root / core.STATE_DIR_NAME
    _check(state, directory=True)
    rows = [_read(root, path) for path in state.glob("query-" + "?" * 64 + ".json")]
    return {"results": sorted(rows, key=lambda row: row["name"]), "total": len(rows)}


def replay(root, request, parser):
    tokens = _read(root, _path(root, request.name))["arguments"]
    args = parser.parse_args(tokens)
    if _arguments(args) != tokens:
        raise core.DocIndexError("Unexpected options in saved query", 3)
    args.root = os.fspath(root)
    if request.offset is not None:
        args.offset = request.offset
    args.export, args.output, args.json = request.export, request.output, request.json
    return args
