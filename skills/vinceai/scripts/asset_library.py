#!/usr/bin/env python3
"""Index local media filenames and search their optional editorial metadata."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tempfile
import unicodedata


EXTENSIONS = {
    "video": "mp4 mov mkv webm m4v avi wmv mpg mpeg mxf ts mts m2ts flv ogv 3gp",
    "image": "png jpg jpeg webp gif svg avif heic heif bmp tif tiff ico jxl apng",
    "audio": "mp3 wav m4a aac flac ogg oga opus aiff aif wma amr mid midi ac3 alac caf",
    "document": "pdf doc docx ppt pptx xls xlsx odt ods odp txt md csv tsv rtf html htm srt vtt ass",
}
KINDS = {"." + ext: kind for kind, extensions in EXTENSIONS.items() for ext in extensions.split()}


def read_json(file):
    with file.open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def write_json_atomic(output, value):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", errors="backslashreplace", newline="\n",
            dir=output.parent, prefix=".asset-index-", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def path_order(value):
    return value.casefold(), value


def scan(root, metadata):
    records, errors = [], []
    skipped_links = 0
    directories = [root]
    while directories:
        directory = directories.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    file = Path(entry.path)
                    relative = file.relative_to(root).as_posix()
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as error:
                        errors.append({"path": relative, "error": error.strerror or str(error)})
                        continue
                    # On Windows, this also skips directory junctions and mounted volumes.
                    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    if stat.S_ISLNK(info.st_mode) or reparse:
                        skipped_links += 1
                    elif stat.S_ISDIR(info.st_mode):
                        directories.append(file)
                    elif stat.S_ISREG(info.st_mode):
                        kind = KINDS.get(file.suffix.casefold())
                        if kind:
                            records.append({
                                **metadata.get(relative, {}),
                                "path": relative,
                                "kind": kind,
                                "size": info.st_size,
                                "mtime": info.st_mtime,
                            })
        except OSError as error:
            errors.append({
                "path": directory.relative_to(root).as_posix(),
                "error": error.strerror or str(error),
            })
    return {
        "version": 1,
        "root": root.as_posix(),
        "count": len(records),
        "skipped_links": skipped_links,
        "scan_error_count": len(errors),
        "scan_errors": sorted(errors, key=lambda item: path_order(item["path"])),
        "records": sorted(records, key=lambda item: path_order(item["path"])),
    }


def normalized(text):
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKC", text.replace("\\", "/")).casefold()
    return " ".join(text.split())


def list_values(value):
    if isinstance(value, str):
        return re.split(r"[,，;；、|]", value)
    return value if isinstance(value, list) else []


def searchable_fields(record):
    path = PurePosixPath(record["path"])
    fields = [
        (record.get("title"), 120, 55),
        (path.stem, 115, 52),
        (path.name, 105, 38),
        (path.as_posix(), 95, 12),
        (record.get("description"), 60, 20),
    ]
    fields.extend((alias, 100, 40) for alias in list_values(record.get("aliases")))
    fields.extend((tag, 92, 34) for tag in list_values(record.get("tags")))
    segments = record.get('segments')
    if isinstance(segments, list):
        fields.extend((segment.get('description'), 82, 29) for segment in segments if isinstance(segment, dict))
    fields.extend((part, 70, 23) for part in path.parts[:-1])
    return [(normalized(text), exact, partial) for text, exact, partial in fields]


def find_records(index, terms, kind, limit):
    queries = {}
    for term in terms:
        query = normalized(term)
        if query:
            queries.setdefault(query, term.strip())
    if not queries:
        raise ValueError("At least one non-empty search term is needed.")

    results = []
    for record in index["records"]:
        if kind and record["kind"] != kind:
            continue
        fields = searchable_fields(record)
        matched, exact_matches, scores = [], [], []
        for query, original in queries.items():
            exact = [weight for text, weight, _ in fields if text == query]
            partial = [
                weight + (8 if text.startswith(query) else 0)
                for text, _, weight in fields if query in text
            ]
            if exact:
                exact_matches.append(original)
            if exact or partial:
                matched.append(original)
                scores.append(max(exact + partial))
        if matched:
            results.append({
                "score": max(scores) + 3 * (len(scores) - 1),
                "matched_terms": matched,
                "exact_terms": exact_matches,
                "record": record,
            })
    results.sort(key=lambda hit: (-hit["score"], *path_order(hit["record"]["path"])))
    return {
        "root": index["root"],
        "terms": list(queries.values()),
        "kind": kind,
        "count": len(results),
        "results": results[:limit],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    indexing = commands.add_parser("index", help="Scan a selected local directory.")
    indexing.add_argument("--root", required=True, type=Path)
    indexing.add_argument("--output", required=True, type=Path)
    indexing.add_argument("--metadata", type=Path, help="JSON keyed by exact relative POSIX path.")
    searching = commands.add_parser("search", help="Search the index using any of the terms.")
    searching.add_argument("--index", required=True, type=Path)
    searching.add_argument("--kind", choices=EXTENSIONS)
    searching.add_argument("--limit", type=int, default=20)
    searching.add_argument("terms", nargs="+", metavar="TERM")
    args = parser.parse_args()

    try:
        if args.command == "index":
            root = args.root.expanduser().resolve(strict=True)
            if not root.is_dir():
                raise ValueError("The indexing root must be a directory.")
            metadata = read_json(args.metadata) if args.metadata else {}
            if not isinstance(metadata, dict) or any(not isinstance(item, dict) for item in metadata.values()):
                raise ValueError("Metadata must map relative paths to JSON objects.")
            index = scan(root, metadata)
            write_json_atomic(args.output, index)
            output = {
                "output": args.output.as_posix(),
                "count": index["count"],
                "skipped_links": index["skipped_links"],
                "scan_error_count": index["scan_error_count"],
            }
        else:
            if args.limit < 1:
                raise ValueError("--limit must be a positive integer.")
            index = read_json(args.index)
            if not isinstance(index, dict) or index.get("version") != 1 or not isinstance(index.get("records"), list):
                raise ValueError("This file is not a version 1 asset index.")
            output = find_records(index, args.terms, args.kind, args.limit)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    main()
