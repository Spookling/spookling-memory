"""A `.spookling` archive (tar.gz): manifest.json, log.jsonl and judgements.jsonl; every view is rebuilt on import."""
from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

from .core import VERSION
from . import integrity
from .store import JUDGEMENTS, LOG, Store, now, parse

FORMAT, ARCHIVE_VERSION = "spookling-memory", 1
MEMBERS = ("manifest.json", LOG, JUDGEMENTS)


def export(log: list[str], dec: list[str], path) -> dict:
    """The two records' lines, as given (Store.export gives the files' own), in one archive. path: a file path or a
    binary file object."""
    manifest = {"format": FORMAT, "version": ARCHIVE_VERSION, "created": now(), "adapter": VERSION,
                "counts": {"log": len(log), "judgements": len(dec)}}
    files = {"manifest.json": json.dumps(manifest, indent=1) + "\n", LOG: "".join(x + "\n" for x in log),
             JUDGEMENTS: "".join(x + "\n" for x in dec)}
    with (tarfile.open(path, "w:gz") if isinstance(path, (str, Path)) else tarfile.open(fileobj=path, mode="w:gz")) as tar:
        for name in MEMBERS:
            data = files[name].encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), 0, 0o600
            tar.addfile(info, io.BytesIO(data))
    return manifest


def read_archive(path) -> tuple[integrity.Read, integrity.Read, dict]:
    """(log, judgements, manifest), read in memory and checked against the manifest: the packaging only. Whether the
    lines are what a server wrote is Store.restore's check."""
    try:
        with (tarfile.open(path, "r:gz") if isinstance(path, (str, Path)) else tarfile.open(fileobj=path, mode="r:gz")) as tar:
            members = {m.name: m for m in tar.getmembers()}
            if sorted(members) != sorted(MEMBERS) or not all(m.isfile() for m in members.values()):
                raise ValueError(f"expected exactly {', '.join(MEMBERS)} as plain files; this archive holds {len(members)} "
                                 "member(s) and they are not those")
            text = {n: tar.extractfile(members[n]).read().decode("utf-8") for n in MEMBERS}
        manifest = json.loads(text["manifest.json"])
    except (tarfile.TarError, OSError, EOFError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"not a readable Spookling Memory archive: {e}") from None
    try:
        log, dec = parse(LOG, text[LOG]), parse(JUDGEMENTS, text[JUDGEMENTS])
    except ValueError as e:
        raise ValueError(f"not a readable Spookling Memory archive: {e}") from None
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT or manifest.get("version") != ARCHIVE_VERSION:
        raise ValueError(f"unknown archive format or version: this server reads {FORMAT} version {ARCHIVE_VERSION}")
    if manifest.get("counts") != {"log": len(log.rows), "judgements": len(dec.rows)}:
        raise ValueError(f"archive is incomplete: its manifest's counts are not the {len(log.rows)} log line(s) and "
                         f"{len(dec.rows)} judgement line(s) found in it")
    return log, dec, manifest


def import_archive(path, folder: str | Path, **adapter) -> Store:
    log, dec, _ = read_archive(path)
    store = Store(folder, **adapter)
    try:
        store.restore(log, dec)
    except BaseException:
        store.close()
        raise
    return store
