"""Single-request JSON bridge for the Windows import dialog."""

import argparse
import contextlib
import io
import json
import sys
from datetime import date
from pathlib import Path

from akb.config import load_config
from akb.errors import AKBError
from akb.importers.instagram import parse_export
from akb.ingestion import import_tiktok
from akb.queries import update_index
from akb.storage import database, processor_lock, save_import


def run(path, request):
    if not path.is_file():
        return {"error": "Save your workspace in AKB Setup first."}
    config = load_config(path)
    action = request["action"]
    if action == "process":
        from akb.cli import extract_knowledge

        limit = request["limit"]
        if type(limit) is not int or not 1 <= limit <= 10:
            return {"error": "Choose a batch of 1 to 10 sources."}
        args = argparse.Namespace(
            limit=limit,
            write_note=False,
            source_id=None,
            reprocess=False,
            fresh=False,
            retry_errors=False,
            dry_run=False,
            no_download=request.get("download") is not True,
        )
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            stats = {"attempted": 0}
            failed = extract_knowledge(config, args, stats=stats)
        if stopped := stats.pop("stopped", ""):
            return {"error": stopped}
        return {"failed": bool(failed), **stats}

    if action not in ("preview", "import"):
        raise ValueError
    source = Path(request["file"])
    if not source.is_file():
        return {"error": "Choose an existing export file."}
    preview = action == "preview"
    instagram = request["platform"] == "Instagram"
    if instagram and source.suffix.lower() != ".json":
        return {"error": "Unzip your Instagram download and select saved_posts.json."}
    if not instagram and source.suffix.lower() not in {".zip", ".txt", ".json"}:
        return {"error": "Choose a TikTok JSON, TXT or original ZIP export."}
    inserted = merged = 0
    if request["platform"] == "Instagram":
        since = date.fromisoformat(request["since"]) if request.get("since") else None
        until = date.fromisoformat(request["until"]) if request.get("until") else None
        if since and until and until <= since:
            return {"error": "The end date must be later than the start date."}
        collections = Path(request["collections"]) if request.get("collections") else None
        if collections and not collections.is_file():
            return {"error": "Choose saved_collections.json or clear the optional field."}
        try:
            result = parse_export(source, collections, since, until)
        except AKBError:
            return {
                "error": "Cannot read the saved posts or collections list. Check that both are Instagram JSON exports and selected in the right fields."
            }
        parsed = len(result.posts)
        groups = len(result.collections)
        counts = result.counts
        if parsed and not preview:
            with processor_lock(config.workspace), database(config.database) as conn:
                inserted, merged = save_import(conn, result)
                update_index(conn, config)
    elif request["platform"] == "TikTok":
        liked = request.get("liked") is True
        if preview:
            try:
                data = import_tiktok(None, source, dry_run=True, include_liked=liked)
            except AKBError:
                return {
                    "error": "Cannot read TikTok activity. Choose the original ZIP or an intact UTF-8 favorites JSON or TXT export."
                }
        else:
            with processor_lock(config.workspace), database(config.database) as conn:
                data = import_tiktok(conn, source, include_liked=liked)
                inserted, merged = data["created"], data["reconciled"]
        parsed, groups, counts = data["parsed"], 0, data["counts"]
    else:
        raise ValueError
    if not parsed:
        return {"error": "No saved items matched. Check the export sections and date range."}
    return dict(
        parsed=parsed, collections=groups, counts=dict(counts), inserted=inserted, merged=merged
    )


def main():
    request = {}
    try:
        request = json.load(sys.stdin)
        result = run(Path(sys.argv[1]), request)
    except (AKBError, OSError, ValueError, KeyError, TypeError):
        result = {
            "error": "Check the export format, file access and workspace. Close other active processing jobs before retrying."
        }
        if isinstance(request, dict) and request.get("action") == "process":
            result = {
                "error": "Processing could not finish. Check AI setup and workspace access. Wait for active jobs to finish before retrying."
            }
    print(json.dumps(result))


if __name__ == "__main__":
    main()
