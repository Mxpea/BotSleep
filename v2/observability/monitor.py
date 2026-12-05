"""L4/Observability MonitorServer: loopback live telemetry dashboard + active LLM steering control."""

from __future__ import annotations

from collections import deque
import http.server
import json
import socketserver
import threading
import time
from typing import Any, Deque, Dict, List, Optional


_HTML_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>BotSleep v2 Remote Telemetry & Steering</title>
<style>
body{font-family:ui-monospace,Consolas,monospace;background:#0f1117;color:#e6edf3;padding:16px;margin:0}
h2{margin:0 0 12px;font-size:18px;color:#58a6ff}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.card{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:6px 0}
input,select,textarea{background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:5px;padding:6px 8px;font-family:inherit;font-size:12px}
button{background:#238636;color:#fff;border:0;border-radius:5px;padding:6px 10px;cursor:pointer;font-family:inherit;font-size:12px}
button.sec{background:#1f6feb}button.warn{background:#9e6a03}button.danger{background:#da3633}
pre{background:#0d1117;padding:10px;border-radius:6px;overflow:auto;max-height:360px;font-size:12px;margin:6px 0}
table{width:100%;border-collapse:collapse;font-size:12px}td,th{border-bottom:1px solid #21262d;padding:4px 6px;text-align:left}
.pill{display:inline-block;padding:2px 7px;border-radius:10px;background:#21262d;font-size:11px;margin:2px}
</style></head><body>
<h2>BotSleep v2 Remote Telemetry &amp; LLM Goal Control</h2>
<div class="grid">
<div class="card">
  <div class="row">
    <button class="sec" onclick="cmd({op:'replan'})">Replan Now</button>
    <button class="warn" onclick="cmd({op:'pause'})">Pause BT</button>
    <button onclick="cmd({op:'resume'})">Resume BT</button>
    <button class="warn" onclick="cmd({op:'release_cooldown',task_id:'all'})">Release Cooldowns</button>
    <button class="danger" onclick="cmd({op:'clear_steering'})">Clear Steering</button>
  </div>
  <div class="row">
    <input id="taskId" placeholder="task_id or item (e.g. minecraft:story/form_obsidian)" style="flex:1">
    <select id="goalType"><option value="select_task">select_task</option><option value="acquire">acquire</option><option value="mine">mine</option><option value="enter_nether">enter_nether</option></select>
    <input id="cnt" type="number" value="1" style="width:58px" title="count">
    <input id="ty" placeholder="Y" style="width:52px" title="target_y">
    <button class="sec" onclick="pin('recommend')">Recommend LLM</button>
    <button class="danger" onclick="pin('force')">Force Now</button>
  </div>
  <div class="row">
    <input id="note" placeholder="Operator note for LLM (e.g. stay underground, mine diamond/obsidian)" style="flex:1">
    <button class="sec" onclick="cmd({op:'set_note',note:note.value})">Send Note</button>
    <button id="forbidBtn" class="warn" onclick="toggleForbid()">Forbid Surface: OFF</button>
  </div>
  <div class="row">
    <input id="banId" placeholder="Ban goal/task_id (comma-separated)" style="flex:1">
    <button class="danger" onclick="banGoals()">Ban</button>
    <input id="lmKind" value="lava_cave" style="width:82px">
    <input id="lmX" placeholder="X" style="width:62px"><input id="lmY" placeholder="Y" style="width:48px"><input id="lmZ" placeholder="Z" style="width:62px">
    <button class="sec" onclick="addLm()">Add Landmark</button>
  </div>
  <div id="statusSummary" style="font-size:12px;margin-top:8px"></div>
  <div id="invBar" style="margin-top:6px"></div>
</div>
<div class="card">
  <strong>Top Candidates (Click to Steer / Force / Ban)</strong>
  <table id="candTbl"><thead><tr><th>#</th><th>Goal / Task</th><th>Tag</th><th>Est</th><th>Actions</th></tr></thead><tbody></tbody></table>
  <div style="margin-top:8px;font-size:12px" id="steeringBox"></div>
</div>
</div>
<div class="card" style="margin-top:12px">
  <strong>Live Telemetry JSON</strong>
  <pre id="out">Loading...</pre>
</div>
<script>
let curForbid=false;
async function cmd(payload){
  const r=await fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const j=await r.json(); console.log('control',j); await p();
}
function pin(mode){
  const g=document.getElementById('goalType').value, it=document.getElementById('taskId').value.trim();
  const c=parseInt(document.getElementById('cnt').value||'1',10)||1;
  const tyRaw=document.getElementById('ty').value.trim();
  const payload={op:'recommend',goal:g,item:it,count:c,mode};
  if(tyRaw!=='') payload.target_y=parseInt(tyRaw,10);
  cmd(payload);
}
function toggleForbid(){ cmd({op:'set_forbid_surface',enabled:!curForbid}); }
function banGoals(){
  const raw=document.getElementById('banId').value.split(',').map(s=>s.trim()).filter(Boolean);
  if(raw.length) cmd({op:'ban_goals',goals:raw});
}
function addLm(){
  const k=document.getElementById('lmKind').value.trim()||'lava_cave';
  const x=parseInt(document.getElementById('lmX').value,10), y=parseInt(document.getElementById('lmY').value,10), z=parseInt(document.getElementById('lmZ').value,10);
  if(!Number.isNaN(x)&&!Number.isNaN(y)&&!Number.isNaN(z)) cmd({op:'add_landmark',kind:k,name:k+'_remote_'+x+'_'+y+'_'+z,x,y,z});
}
async function p(){
  const r=await fetch('/api/snapshot'); const d=await r.json();
  const bt=d.bt||{}, comp=d.competition||{}, st=d.steering||{};
  curForbid=!!st.forbid_surface_return;
  const fb=document.getElementById('forbidBtn');
  fb.textContent='Forbid Surface: '+(curForbid?'ON':'OFF'); fb.className=curForbid?'danger':'warn';
  document.getElementById('statusSummary').innerHTML=
    `<b>Pos:</b> ${JSON.stringify(bt.pos)} (${bt.dimension}) | <b>HP:</b> ${(bt.health||0).toFixed(1)} <b>Food:</b> ${bt.food} | <b>Score:</b> ${comp.total_score||0} (${comp.completed_count||0}) | <b>Branch:</b> ${bt.active_branch} | <b>Goal:</b> ${bt.active_goal}:${bt.goal_status} | <b>Last:</b> ${bt.last_outcome||'-'} / ${bt.last_failure||'-'}`;
  const inv=d.inventory_counts||{};
  document.getElementById('invBar').innerHTML=Object.entries(inv).sort((a,b)=>b[1]-a[1]).slice(0,18).map(([k,v])=>`<span class="pill">${k}:${v}</span>`).join('');
  document.getElementById('steeringBox').textContent='Steering: '+JSON.stringify(st);
  const tb=document.querySelector('#candTbl tbody'); tb.innerHTML='';
  (d.candidates||[]).forEach((c,i)=>{
    const tr=document.createElement('tr');
    const lbl=c.goal==='select_task'?c.item:`${c.goal}(${c.item}x${c.count})`;
    tr.innerHTML=`<td>${i+1}</td><td>${lbl}</td><td>${c.priority_tag}${c.points?' '+c.points+'pt':''}</td><td>${c.est_steps}</td><td></td>`;
    const td=tr.lastChild;
    const b1=document.createElement('button'); b1.className='sec'; b1.textContent='Pin'; b1.onclick=()=>cmd({op:'recommend',goal:c.goal,item:c.item,count:c.count,mode:'recommend'});
    const b2=document.createElement('button'); b2.className='danger'; b2.textContent='Force'; b2.style.marginLeft='4px'; b2.onclick=()=>cmd({op:'recommend',goal:c.goal,item:c.item,count:c.count,mode:'force'});
    const b3=document.createElement('button'); b3.className='warn'; b3.textContent='Ban'; b3.style.marginLeft='4px'; b3.onclick=()=>cmd({op:'ban_goals',goals:[c.item]});
    td.append(b1,b2,b3); tb.appendChild(tr);
  });
  document.getElementById('out').textContent=JSON.stringify(d,null,2);
}
p();setInterval(p,1500);
</script></body></html>"""


class MonitorServer:
    """Loopback-only HTTP server serving live v2 telemetry snapshots and active LLM steering controls."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 18930,
        max_events: int = 100,
        control_token: str = "",
    ) -> None:
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("MonitorServer host must be a loopback address")
        self.host = host
        self.port = int(port)
        self.control_token = str(control_token or "")
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "engine": "v2",
            "updated_at": time.time(),
            "bt": {},
            "inventory_counts": {},
            "gateway": {"cache_hit_ratio": 0.0, "cache_hits": 0, "cache_misses": 0},
            "llm": {"confirmed_model": "未确认", "prompt_tokens": 0, "completion_tokens": 0, "ratio": 0.0},
            "pending_frozen": False,
            "competition": None,
            "candidates": [],
            "steering": {},
            "control": {"pending_count": 0, "last_results": []},
        }
        self._events: Deque[Dict[str, Any]] = deque(maxlen=max_events)
        self._cmd_queue: Deque[Dict[str, Any]] = deque(maxlen=128)
        self._cmd_results: Deque[Dict[str, Any]] = deque(maxlen=25)
        self._cmd_seq: int = 0
        self._server: Optional[socketserver.TCPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.address: str = ""

    def publish(self, event: Dict[str, Any]) -> None:
        with self._lock:
            self._events.append(event)
            self._state["updated_at"] = time.time()

    def update_snapshot(self, **sections: Any) -> None:
        with self._lock:
            self._state.update(sections)
            self._state["control"] = {
                "pending_count": len(self._cmd_queue),
                "last_results": list(self._cmd_results)[-10:],
            }
            self._state["updated_at"] = time.time()

    def enqueue_command(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Thread-safely queue one remote control command for execution on the BT main thread."""
        op = str(cmd.get("op") or cmd.get("action") or "").strip()
        if not op:
            raise ValueError("missing_control_op")
        with self._lock:
            self._cmd_seq += 1
            entry = {
                **cmd,
                "op": op,
                "cmd_id": f"cmd_{self._cmd_seq}",
                "queued_at": time.time(),
            }
            self._cmd_queue.append(entry)
            self._state["control"] = {
                "pending_count": len(self._cmd_queue),
                "last_results": list(self._cmd_results)[-10:],
            }
            return dict(entry)

    def drain_commands(self) -> List[Dict[str, Any]]:
        with self._lock:
            if not self._cmd_queue:
                return []
            drained = list(self._cmd_queue)
            self._cmd_queue.clear()
            return drained

    def record_command_result(self, cmd_id: str, result: Dict[str, Any]) -> None:
        with self._lock:
            self._cmd_results.append({
                "cmd_id": cmd_id,
                "handled_at": time.time(),
                **result,
            })
            self._state["control"] = {
                "pending_count": len(self._cmd_queue),
                "last_results": list(self._cmd_results)[-10:],
            }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {**self._state, "recent_events": list(self._events)[-20:]}

    def start(self) -> "MonitorServer":
        mon = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path.startswith("/api/snapshot"):
                    self._send_json(200, mon.snapshot())
                elif self.path.startswith("/api/candidates"):
                    snap = mon.snapshot()
                    self._send_json(200, {
                        "candidates": snap.get("candidates", []),
                        "steering": snap.get("steering", {}),
                    })
                else:
                    body = _HTML_PAGE.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_POST(self) -> None:
                if not self.path.startswith("/api/control"):
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return
                if mon.control_token:
                    auth = str(self.headers.get("Authorization") or "")
                    if auth != f"Bearer {mon.control_token}":
                        self._send_json(403, {"ok": False, "error": "forbidden"})
                        return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                    return
                if length <= 0 or length > 65536:
                    self._send_json(400, {"ok": False, "error": "invalid_body_size"})
                    return
                try:
                    raw = self.rfile.read(length).decode("utf-8")
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError("json_object_required")
                    queued = mon.enqueue_command(data)
                    self._send_json(202, {"ok": True, "queued": True, "command": queued})
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})

        class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = _Server((self.host, self.port), Handler)
        actual_port = self._server.server_address[1]
        self.address = f"http://{self.host}:{actual_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, name="v2-monitor", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
