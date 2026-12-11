"""spookling-memory serve | mcp | export | import: the local memory server over the algorithm in core/."""
from __future__ import annotations

import argparse
import json


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="spookling-memory", description="Spookling Memory, the local memory server")
    sub = p.add_subparsers(dest="cmd", required=True)
    from .address import PORT
    sub.add_parser("mcp", help="stdio MCP server; talks to the running `serve`, found through its address file")
    for name, what in (("serve", "run the HTTP API on 127.0.0.1"), ("export", "write a .spookling archive"),
                       ("import", "restore a .spookling archive into an empty folder")):
        s = sub.add_parser(name, help=what)
        s.add_argument("--folder", default=".memory", help="the memory folder (default .memory)")
        if name == "serve":
            s.add_argument("--port", type=int, default=PORT, help=f"the port to ask for first (default {PORT}); if it is "
                                                                   "taken, the server takes a free one")
            s.add_argument("--require-signed", action="store_true",
                           help="take only requests that carry this server's stamp, each one once: Spookling's hooks "
                                "and tools stamp theirs, plain curl gets 401 (default: off)")
            s.add_argument("--model-ingest", action="store_true",
                           help="offer the memory_ingest MCP tool, so the model can write turns into the log itself "
                                "(default: off; the hooks record the conversation without it)")
            s.add_argument("--no-seals", action="store_true",
                           help="do not seal or check log.jsonl and judgements.jsonl, so an edit made to them outside "
                                "the server is not noticed (default: sealed and checked at every start; kept sentences "
                                "and imported archives are checked either way)")
            s.add_argument("--model", help="tagger for tagging and the slow path: an OpenRouter model id, or codex for "
                                           "your Codex subscription (default: the adapter's, Haiku 4.5)")
            s.add_argument("--decider", help="decision model for every gate (typesafe/jev-1.14 on OpenRouter): typed "
                                             "Choice and Noul questions, each gated on its probability (default: off)")
            s.add_argument("--decide-threshold", type=float, default=0.8, help="Noul probability a gate needs (default 0.8)")
        else:
            s.add_argument("file")
    a = p.parse_args(argv)
    if a.cmd == "serve":
        from .api import serve as run
        from .subscription import adapter

        run(a.folder, a.port, require_signed=a.require_signed, model_ingest=a.model_ingest, seals=not a.no_seals,
            **adapter(a.model, a.decider, a.decide_threshold))
    elif a.cmd == "mcp":
        from .mcp import main as run

        run()
    elif a.cmd == "export":
        from .store import Store

        store = Store(a.folder)
        try:
            print(json.dumps(store.export(a.file)))
        finally:
            store.close()
    else:
        from .portability import read_archive
        from .store import Store

        log, dec, _ = read_archive(a.file)  # as import_archive, which gives the store and not restore's reply
        store = Store(a.folder)
        try:
            out = store.restore(log, dec)
        finally:
            store.close()
        print(f"restored {a.file} into {a.folder}: {out['events']} turns, {out['judgements']} judgements")
        if "note" in out:  # what could not be held against a seal
            print(out["note"])
