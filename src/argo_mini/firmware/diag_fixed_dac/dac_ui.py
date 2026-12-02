#!/usr/bin/env python3
"""Web page for the fixed-DAC motor test (needs diag_fixed_dac.ino on the ESP32).
Run: python3 dac_ui.py   then open the printed link.  Ctrl+C quits and frees the port."""
import json, secrets, signal, socket, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import serial

HTTP_PORT = 8777
KEY = secrets.token_urlsafe(6)

ser = serial.Serial(); ser.port = '/dev/esp32'; ser.baudrate = 115200; ser.timeout = 0.1
ser.dtr = False; ser.rts = False; ser.exclusive = True; ser.open()
wlock, runlock = threading.Lock(), threading.Lock()
done = threading.Event(); go = threading.Event()
rows = []
opened = time.time()

def send(text):
    with wlock:
        ser.write((text + '\n').encode()); ser.flush()

def reader():
    buf = b''
    while True:
        try:
            buf += ser.read(ser.in_waiting or 1)
        except Exception:
            time.sleep(0.5); continue
        *lines, buf = buf.split(b'\n')
        for raw in lines:
            p = raw.decode(errors='ignore').split()
            if not p: continue
            if p[0] == 'GO': go.set()
            elif p[0] == 'DONE': done.set()
            elif p[0] == 'H' and len(p) == 14:
                try: rows.append([int(x) for x in p[1:]])
                except ValueError: pass

def summarise(dl, dr, secs):
    if not rows: return {'error': 'No sensor data came back from the board.'}
    f = rows[-1]
    wl, wr, gl, gr = f[1:4], f[4:7], f[7:10], f[10:13]
    series = []
    for a, b in zip(rows, rows[1:]):
        dt = (b[0] - a[0]) / 1000
        if dt > 0.05:
            series.append([round(b[0] / 1000, 2), round((sum(b[1:4]) - sum(a[1:4])) / dt),
                           round((sum(b[4:7]) - sum(a[4:7])) / dt)])
    # ratio after the first second, once the throttle ramp has finished
    ratio = None
    base = next((r for r in rows if r[0] >= 1000), None)
    if base and sum(f[4:7]) - sum(base[4:7]) >= 20:
        ratio = round((sum(f[1:4]) - sum(base[1:4])) / (sum(f[4:7]) - sum(base[4:7])), 2)
    notes = []
    for name, w, g in (('Left', wl, gl), ('Right', wr, gr)):
        drive = dl if name == 'Left' else dr
        if drive and sum(w) == 0:
            notes.append(f'{name}: no counts at all (wheel did not turn, or no sensor signal).')
        elif sum(w) >= 15 and max(w) - min(w) > max(3, 0.15 * max(w)):
            notes.append(f'{name}: sensor wires are uneven {w}.')
        if sum(g): notes.append(f'{name}: {sum(g)} too-fast edges (possible noise).')
    return {'dl': dl, 'dr': dr, 'secs': secs, 'wl': wl, 'wr': wr, 'gl': sum(gl), 'gr': sum(gr),
            'ratio': ratio, 'series': series, 'notes': notes}

def run(dl, dr, secs):
    if not runlock.acquire(blocking=False): return {'error': 'A test is already running.'}
    try:
        wait = 6 - (time.time() - opened)
        if wait > 0: return {'error': f'Board still settling, try again in {wait:.0f} s.'}
        rows.clear(); go.clear(); done.clear()
        send(f'T {dl} {dr} {secs}')
        if not go.wait(2):
            send('S'); return {'error': 'No reply. Is the diag_fixed_dac sketch on the board?'}
        finished = done.wait(secs + 2)
        out = summarise(dl, dr, secs)
        if not finished:
            send('S'); out['error'] = 'The board did not confirm it stopped. Cut motor power if wheels still turn.'
        with open('/home/argo/argo_dac_tests.jsonl', 'a') as log:
            log.write(json.dumps({'time': time.time(), **out}) + '\n')
        return out
    finally:
        runlock.release()

PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Motor DAC test</title><style>
body{font:16px system-ui,sans-serif;background:#15130f;color:#eee;margin:0;padding:16px;max-width:620px;margin:auto}
h1{font-size:20px}h2{font-size:15px;margin:18px 0 6px;color:#e2b35c}
button{font:inherit;padding:12px 0;border-radius:10px;border:1px solid #555;background:#26221b;color:#eee}
button.on{background:#e2b35c;color:#111;font-weight:700}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
#run,#stop{width:100%;font-size:22px;font-weight:700;padding:20px 0;margin-top:12px}
#run{background:#2e7d4f}#run:disabled{opacity:.35}#stop{background:#c0392b}
.card{background:#211e18;border-radius:10px;padding:10px;margin-top:10px;font-size:14px;overflow-x:auto}
table{border-collapse:collapse;width:100%}td,th{padding:3px 6px;text-align:right}.warn{color:#ff9f6e}
label{display:block;margin-top:10px}</style></head><body>
<h1>Motor DAC test (no speed control)</h1>
<div>Drives <b>toward the camera</b>. Stops by itself. Keep a hand on the motor power switch.</div>
<h2>Left channel DAC</h2><div class="grid" id="L"></div>
<h2>Right channel DAC</h2><div class="grid" id="R"></div>
<label><input type="checkbox" id="link" checked> Same level on both</label>
<h2>Run time</h2><div class="grid" id="T"></div>
<label><input type="checkbox" id="arm"> Path ahead is clear</label>
<button id="run" disabled>RUN TEST</button><button id="stop">STOP</button>
<div id="msg" class="card">Start at 108. Go up one level at a time. Above 120 may be fast.</div><div id="out"></div>
<script>
const key=new URLSearchParams(location.search).get('key'), $=i=>document.getElementById(i);
const LV=[0,104,108,112,116,120,125,130], st={L:108,R:108,T:2};
function draw(id,vals){const e=$(id);e.innerHTML='';vals.forEach(v=>{const b=document.createElement('button');
 b.textContent=id=='T'?v+' s':(v||'off');b.className=st[id]==v?'on':'';
 b.onclick=()=>{st[id]=v;if(id!='T'&&$('link').checked)st.L=st.R=v;$('arm').checked=false;$('run').disabled=true;all()};e.appendChild(b)})}
function all(){draw('L',LV);draw('R',LV);draw('T',[1,2,3,4])}all();
$('arm').onchange=()=>$('run').disabled=!$('arm').checked;
const api=(p,b)=>fetch(p,{method:'POST',headers:{'X-Key':key},body:JSON.stringify(b||{})}).then(r=>r.json());
function stop(){api('/stop').then(()=>$('msg').textContent='Stop sent.').catch(()=>$('msg').textContent='COULD NOT SEND STOP - cut motor power')}
$('stop').onpointerdown=stop;document.addEventListener('keydown',e=>{if(e.key==' '||e.key=='Escape'){e.preventDefault();stop()}});
$('run').onclick=async()=>{$('run').disabled=true;$('arm').checked=false;$('msg').textContent='Running...';
 try{const d=await api('/run',{l:st.L,r:st.R,s:st.T});$('msg').textContent=d.error||'Finished. Did it go straight, or curve left or right?';if(d.wl)show(d)}
 catch(e){$('msg').textContent='Lost connection. Cut motor power if wheels still turn.'}};
function show(d){const sum=a=>a.reduce((x,y)=>x+y,0),c=document.createElement('div');c.className='card';
 c.innerHTML=`<b>DAC ${d.dl} / ${d.dr}, ${d.secs} s</b><table><tr><th></th><th>wire A</th><th>wire B</th><th>wire C</th><th>total</th><th>noise</th></tr>
 <tr><th>Left</th>${d.wl.map(v=>`<td>${v}</td>`).join('')}<td>${sum(d.wl)}</td><td>${d.gl}</td></tr>
 <tr><th>Right</th>${d.wr.map(v=>`<td>${v}</td>`).join('')}<td>${sum(d.wr)}</td><td>${d.gr}</td></tr></table>
 <div>Left / right ticks after 1 s: <b>${d.ratio??'not enough data'}</b> (about 1.5 = equal wheel speed, if sensors are right)</div>
 ${d.notes.map(n=>`<div class="warn">${n}</div>`).join('')}
 <details><summary>Ticks per second over time</summary><table><tr><th>time s</th><th>left</th><th>right</th></tr>
 ${d.series.map(r=>`<tr><td>${r[0]}</td><td>${r[1]}</td><td>${r[2]}</td></tr>`).join('')}</table></details>`;$('out').prepend(c)}
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, code, body, kind='application/json'):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code); self.send_header('Content-Type', kind + '; charset=utf-8')
        self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        u = urlparse(self.path)
        if u.path != '/' or parse_qs(u.query).get('key', [''])[0] != KEY:
            return self.reply(403, {'error': 'use the link printed by dac_ui.py'})
        self.reply(200, PAGE, 'text/html')
    def do_POST(self):
        if self.headers.get('X-Key') != KEY: return self.reply(403, {'error': 'bad key'})
        if self.path == '/stop':
            send('S'); return self.reply(200, {'ok': True})
        if self.path != '/run': return self.reply(404, {'error': 'not found'})
        try:
            b = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
            dl = max(0, min(135, int(b['l']))); dr = max(0, min(135, int(b['r'])))
            secs = max(0.5, min(4.0, float(b['s'])))
        except Exception:
            return self.reply(400, {'error': 'bad request'})
        self.reply(200, run(dl, dr, secs))

def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(('10.255.255.255', 1))
        return s.getsockname()[0]
    except OSError:
        return '127.0.0.1'

def main():
    threading.Thread(target=reader, daemon=True).start()
    srv = ThreadingHTTPServer(('0.0.0.0', HTTP_PORT), H)
    def term(*_): raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, term)
    print(f'Open:  http://{lan_ip()}:{HTTP_PORT}/?key={KEY}', flush=True)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        send('S'); ser.close()

if __name__ == '__main__':
    main()
