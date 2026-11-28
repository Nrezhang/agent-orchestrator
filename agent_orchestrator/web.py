"""Read-only localhost dashboard over the same ledger as the terminal."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .store import Store

from .web_ui import HTML
from .graph import active_tree
from .inbox import present
from .engine import account_limits


def serve(root: object, port: int, monitor_limits: bool = False) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            host = self.headers.get("Host", "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                self.send_error(403)
                return
            url = urlparse(self.path)
            if url.path in ("/", "/graph"):
                content, mime = HTML.encode(), "text/html; charset=utf-8"
            elif url.path in ("/api/state", "/api/chat"):
                store = Store(root)
                try:
                    if url.path == "/api/state":
                        store.db.execute('BEGIN')
                        result = store.snapshot(verify=False)
                        if monitor_limits:
                            result['usage']['account_limits'] = account_limits()
                        result['inbox'] = present(result['inbox'], result['chats'], result['tasks'],
                                                  store.rows('SELECT * FROM lead_questions'))
                        result['graph'] = active_tree(store.db, result['chats'])
                        for chat in result['graph']:
                            recent = store.rows("SELECT substr(text,1,240) text FROM messages WHERE chat=? AND role IN ('agent','tool') ORDER BY id DESC LIMIT 1", (chat['id'],))
                            chat['activity'] = recent[0]['text'] if recent else ''
                    else:
                        id_ = parse_qs(url.query).get("id", [""])[0]
                        chat = store.chat(id_)
                        result = [message for message in store.transcript(id_) if message['id'] > chat.get('display_after', 0)]
                    content, mime = json.dumps(result).encode(), "application/json"
                except ValueError:
                    self.send_error(404)
                    return
                finally:
                    store.close()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Agent Orchestrator: http://127.0.0.1:{server.server_port} (read-only)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
