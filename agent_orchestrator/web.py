"""Read-only localhost dashboard over the same ledger as the terminal."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .store import Store

HTML = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Agent Orchestrator</title><style>
:root{color-scheme:dark;font:15px/1.6 ui-monospace,SFMono-Regular,monospace;background:#15191d;color:#e4e8ed}
*{box-sizing:border-box}body{margin:0}header{padding:22px 28px;border-bottom:1px solid #384149;display:flex;justify-content:space-between}
strong{color:#8dd4dd}main{display:grid;grid-template-columns:290px 1fr;min-height:calc(100vh - 80px)}aside{padding:24px;border-right:1px solid #384149}
button{display:block;text-align:left;background:none;color:inherit;border:0;width:100%;padding:12px;cursor:pointer;font:inherit}
button:hover,button[aria-pressed=true]{background:#26313b}button:focus-visible{outline:2px solid #8dd4dd}
small{display:block;color:#b3bcc8}article{padding:24px 36px;max-width:1100px}h2{font-size:18px}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit}
.message{margin:28px 0}.role{color:#8dd4dd}details{margin:20px 0;border-top:1px solid #384149;padding-top:16px}
@media(max-width:700px){main{grid-template-columns:1fr}aside{border-right:0;border-bottom:1px solid #384149}article{padding:20px}}
</style><header><strong>Agent Orchestrator</strong><span id="usage">Connecting…</span></header>
<main><aside><div>Conversations</div><nav id="chats"></nav><details open><summary>Needs you</summary><div id="inbox"></div></details>
<details><summary>Task ledger</summary><div id="tasks"></div></details></aside><article><h2 id="title">Choose a conversation</h2><small id="meta"></small><div id="messages"></div></article></main>
<script>
let selected=null;
const el=(name,text)=>{const n=document.createElement(name);n.textContent=text;return n};
async function refresh(){try{
 const response=await fetch('/api/state');if(!response.ok)throw Error(response.status);const s=await response.json();
 const u=s.usage;document.querySelector('#usage').textContent=`${s.chats.filter(c=>c.status==='running').length} running | ${u.input_tokens+u.output_tokens} tokens | ${s.inbox.length} need you`;
 const nav=document.querySelector('#chats');nav.replaceChildren();
 for(const c of s.chats){const b=el('button',`${c.role==='lead'?'●':'↳'} ${c.name}`);b.append(el('small',`${c.project_name} / ${c.skill} / ${c.status}`));b.setAttribute('aria-pressed',String(c.id===selected));b.onclick=()=>{selected=c.id;refresh()};nav.append(b)}
 if(!selected&&s.chats.length)selected=s.chats[0].id;
 for(const [selector,items] of [['#inbox',s.inbox.map(i=>`#${i.id} ${i.question}`)],['#tasks',s.tasks.map(t=>`${t.title}: ${t.status} (${t.skill})`)]]){const node=document.querySelector(selector);node.replaceChildren(...items.map(i=>el('p',i)))}
 const c=s.chats.find(c=>c.id===selected);if(c){document.querySelector('#title').textContent=c.name;document.querySelector('#meta').textContent=`${c.skill} | ${c.branch||'lead'} | ${c.status}`;
 const r=await fetch('/api/chat?id='+encodeURIComponent(selected));if(!r.ok)throw Error(r.status);const messages=await r.json();const list=document.querySelector('#messages');list.replaceChildren();
 for(const m of messages){const d=el('section','');d.className='message';const label=el('div',m.role);label.className='role';d.append(label,el('pre',m.text));list.append(d)}}
 }catch(e){document.querySelector('#usage').textContent='Connection unavailable; retrying'}}
refresh();setInterval(refresh,2000);
</script></html>"""


def serve(root: object, port: int) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            host = self.headers.get("Host", "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                self.send_error(403)
                return
            url = urlparse(self.path)
            if url.path == "/":
                content, mime = HTML.encode(), "text/html; charset=utf-8"
            elif url.path in ("/api/state", "/api/chat"):
                store = Store(root)
                try:
                    if url.path == "/api/state":
                        result = store.snapshot()
                    else:
                        id_ = parse_qs(url.query).get("id", [""])[0]
                        store.chat(id_)
                        result = store.transcript(id_)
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
