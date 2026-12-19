#!/bin/sh
# Serve the test page at http://127.0.0.1:8247/web/ (module workers and wasm need http, not file://).
# Every response says "Cache-Control: no-cache", so the browser asks the server for each file on every
# load (an unchanged file still comes back as a short 304) and never runs an old copy after an edit.
cd "$(dirname "$0")" && exec python3 -c '
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer, test

class NoCache(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

test(HandlerClass=partial(NoCache, directory="."), ServerClass=ThreadingHTTPServer, port=int(sys.argv[1]), bind="127.0.0.1")
' "${PORT:-8247}"
