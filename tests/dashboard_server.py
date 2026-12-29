"""Sandboxed preview of real dashboard assets with in-memory, test-only APIs.

Run: python tests/dashboard_server.py --port 0
This server binds only loopback and never calls KiraAI or an LLM.
"""

import argparse
import mimetypes
import re
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

WEB = Path(__file__).resolve().parents[1] / "web"
PARENT = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>Reminder dashboard isolated test</title></head><body style="margin:0;background:#181824;color:white">
<div style="padding:10px">隔离测试：内存测试数据，不连接 Kira 或 LLM。
<span id="request-count">Mock POST requests: 0</span></div>
<iframe title="Reminder dashboard test" src="/dashboard/index.html" style="width:100%;height:calc(100vh - 45px);border:0"
sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-downloads"></iframe>
<script>let calls=0;window.addEventListener('message',e=>{
if(e.origin===location.origin && e.data?.kind==='mock-post'){
document.getElementById('request-count').textContent='Mock POST requests: '+(++calls);
}});</script></body></html>"""
BRIDGE = """(() => {
const state = {
 'Test:dm:alice': {
  reminders: [
   {job_id:'job1',content:'隔离测试：喝水提醒',time:'2030-01-01 10:00',repeat:'none',creator_id:'alice',owner_id:'alice',creator_name:'Alice'},
   {job_id:'important',content:'隔离测试：重要提醒',time:'2030-01-01 11:00',repeat:'none',important:true,creator_id:'alice',owner_id:'alice',creator_name:'Alice'}
  ], deliveries: []
 },
 'Test:gm:group': {
  reminders:[{job_id:'group1',content:'隔离测试：群聊提醒',time:'2030-01-01 12:00',repeat:'none',creator_id:'bob',owner_id:'bob',creator_name:'Bob'}],
  deliveries:[]
 }
};
const preview = new URLSearchParams(location.search);
if(preview.has('random_edit')) {
 const base={content:'隔离测试：随机喝水提醒',repeat:'none',creator_id:'alice',owner_id:'alice',creator_name:'Alice',is_random:true,random_batch_id:'batch-demo',random_total:3,time_range:{start:'2030-01-01 09:00',end:'2030-01-01 18:00'}};
 state['Test:dm:alice'].reminders=[
  {...base,job_id:'random-1',time:'2030-01-01 10:00',random_index:1},
  {...base,job_id:'random-2',time:'2030-01-01 14:00',random_index:2,paused:true},
  {...base,job_id:'random-past',time:'2000-01-01 10:00',random_index:3,is_overdue_once:true}
 ];
}
if (preview.has('stress')) {
 const r = state['Test:dm:alice'].reminders[0];
 Object.assign(r, {
  content:'https://example.invalid/'+'long_reminder_segment_'.repeat(16),
  creator_id:'long-name-test',creator_name:'long_display_name_'.repeat(8),
  category:'long_category_'.repeat(8),action:'test_only_action_name_'.repeat(8),
  important:true,paused:true,repeat:'interval',interval_minutes:1440
 });
 const sid = 'Test:dm:'+'session_identifier_'.repeat(8);
 state[sid] = {reminders:[{...r,job_id:'long-session-job'}],deliveries:[]};
}
const listSize = Math.min(100, Math.max(0, Number(preview.get('list_size')) || 0));
const readDelay = Math.min(2000, Math.max(0, Number(preview.get('read_delay')) || 0));
for(let i=2;i<listSize;i++) state['Test:dm:alice'].reminders.push({
 job_id:'scroll-test-'+i,content:'隔离滚动测试 '+i,time:'2030-01-01 12:00',repeat:'none',creator_id:'alice',owner_id:'alice',creator_name:'Alice'
});
state['Test:dm:alice'].deliveries.push({delivery_id:'delivery1',job_id:'job1',status:'unconfirmed',reminder:{...state['Test:dm:alice'].reminders[0]}});
if (preview.has('recurring')) {
 state['Test:dm:alice'].reminders = [
  {job_id:'daily',content:'隔离测试：每日提醒',time:'2030-01-01 10:00',repeat:'daily',next_run_time:'2030-01-02 10:00',schedule_status:'scheduled',creator_id:'alice',owner_id:'alice',creator_name:'Alice'},
  {job_id:'paused',content:'隔离测试：暂停的每周提醒',time:'2030-01-01 11:00',repeat:'weekly',paused:true,next_run_time:null,schedule_status:'paused',creator_id:'alice',owner_id:'alice',creator_name:'Alice'},
  {job_id:'missing',content:'隔离测试：未登记的每月提醒',time:'2030-01-31 12:00',repeat:'monthly',next_run_time:null,schedule_status:'missing',creator_id:'alice',owner_id:'alice',creator_name:'Alice'}
 ];
 state['Test:dm:alice'].deliveries = [];
}
if (preview.has('delivery_times')) {
 const r = {...state['Test:dm:alice'].reminders[0],time:'2030-01-01 09:30',repeat:'daily'};
 state['Test:dm:alice'].reminders[0] = r;
 state['Test:dm:alice'].deliveries = [
  {delivery_id:'time-normal',job_id:r.job_id,status:'unconfirmed',created_at:'2030-06-02T09:30:00',updated_at:'2030-06-02T09:42:12',attempt_count:1,reminder:{...r}},
  {delivery_id:'time-legacy',job_id:r.job_id,status:'legacy_unconfirmed',created_at:'2030-06-02T18:40:00',attempt_count:0,reminder:{...r,time:'2030-06-02 13:00',repeat:'none'}},
  {delivery_id:'time-coalesced',job_id:r.job_id,status:'unconfirmed',created_at:'2030-06-02T09:30:00',missed_count:2,latest_due_at:'2030-06-04T09:30:00',attempt_count:1,reminder:{...r}}
 ];
}
const copy = value => JSON.parse(JSON.stringify(value));
const ok = data => ({status:'ok',data});
const error = msg => ({status:'error',msg});
const tokens = new Map();
const future = r => r.time > new Date().getFullYear()+'-01-01 00:00';
const batchOf = (s,r) => s.reminders.filter(item=>item.random_batch_id===r.random_batch_id);
let sessionReads = 0;
window.PluginPageContext = {
 ready: async () => ({pluginId:'reminder_plugin',locale:preview.get('locale')==='en'?'en':'zh'}),
 onContext: () => () => {},
 api: {
  async get(endpoint) {
   if(readDelay) await new Promise(resolve=>setTimeout(resolve,readDelay));
   if(endpoint==='sessions') {
    // Simulate external reminder changes only in the opt-in scan preview.
    if(preview.has('scan_update') && ++sessionReads===2) {
     for(const r of state['Test:dm:alice'].reminders) r.creator_name='Alice（新昵称）';
     const r={job_id:'scan-new',content:'隔离测试：新用户的提醒',time:'2030-01-01 13:00',repeat:'none',creator_id:'charlie',owner_id:'charlie',creator_name:'Charlie'};
     state['Test:dm:alice'].reminders.push(r);
     state['Test:dm:charlie']={reminders:[{...r,job_id:'scan-new-session'}],deliveries:[]};
    }
    return ok(Object.entries(state).map(([id,s])=>({id,count:s.reminders.length,users:[...new Map(s.reminders.map(r=>[r.creator_id,{id:r.creator_id,name:r.creator_name}])).values()]})));
   }
   const [kind,...parts]=endpoint.split('/'); const sid=decodeURIComponent(parts.join('/'));
   if(!state[sid] || !['reminders','deliveries'].includes(kind)) return error('Test session not found');
   if(kind==='reminders') return {status:'ok',server_timezone:'UTC+08:00',data:state[sid].reminders.map(r=>({...copy(r),web_revision:JSON.stringify(r),web_editable:(!r.is_random || future(r)) && r.source!=='autonomous',...(r.is_random?{web_batch_revision:JSON.stringify(batchOf(state[sid],r)),web_batch_editable_count:batchOf(state[sid],r).filter(future).length}:{})}))};
   return ok(copy(state[sid][kind]));
  },
  async post(endpoint,payload) {
   window.parent.postMessage({kind:'mock-post'},location.origin);
   console.info('Mock POST',endpoint);
   await new Promise(resolve=>setTimeout(resolve,200));
   const s=state[payload.session_id]; if(!s) return error('Test session not found');
   const action=endpoint.split('/')[1];
   if(endpoint.startsWith('deliveries/')) {
    const d=s.deliveries.find(d=>d.delivery_id===payload.delivery_id);
    if(!d) return error('Test delivery not found');
    if(action==='dismiss') s.deliveries=s.deliveries.filter(item=>item!==d);
    else return error('Only dismiss is supported');
   } else if(action==='confirm-delete') {
    const key=payload.session_id+':'+payload.confirm_token;
    const job=tokens.get(key);if(!job) return error('令牌无效或已过期');
    s.reminders=s.reminders.filter(r=>r.job_id!==job);tokens.delete(key);
   } else {
    const r=s.reminders.find(r=>r.job_id===payload.job_id);if(!r) return error('Test reminder not found');
    if(action==='delete') {
     if(r.important){
      tokens.set(payload.session_id+':testtoken',r.job_id);
      return {...error('注意：这是重要提醒\\n请确认删除令牌: testtoken'),code:'confirmation_required',confirm_token:'testtoken'};
     }
     s.reminders=s.reminders.filter(item=>item!==r);
    } else if(action==='edit' || action==='importance') {
     if(payload.revision!==JSON.stringify(payload.edit_batch?batchOf(s,r):r)) return {...error('Changed'),code:'conflict'};
     if(action==='importance') r.important=payload.important;
     else for(const item of payload.edit_batch?batchOf(s,r).filter(future):[r]) Object.assign(item,payload.changes);
    } else if(action==='pause') r.paused=true;
    else if(action==='resume') r.paused=false;
    else return error('Invalid test action');
   }
   const detail = preview.has('stress') ? 'long_notification_segment_'.repeat(8) : '';
   return {status:'ok',msg:'隔离测试操作成功（无真实副作用）：'+endpoint+' / '+(payload.job_id||payload.delivery_id||'')+detail};
  }
 }
};
})();"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        route = urlsplit(self.path).path
        if route == "/":
            body, content_type = PARENT, "text/html"
            query = urlsplit(self.path).query
            if query:
                body = body.replace(
                    'src="/dashboard/index.html"',
                    f'src="/dashboard/index.html?{escape(query, quote=True)}"',
                )
        elif route == "/dashboard/test-bridge.js":
            body, content_type = BRIDGE, "text/javascript"
        elif route == "/style-probe":
            # Reuse the production stylesheet order instead of maintaining a copy.
            links = re.findall(
                r'<link rel="stylesheet" href="[^"]+">',
                (WEB / "index.html").read_text(encoding="utf-8"),
            )
            body = (Path(__file__).parent / "style_probe.html").read_text(
                encoding="utf-8"
            )
            body = body.replace("<!-- DASHBOARD_STYLES -->", "\n".join(links))
            content_type = "text/html"
        elif route.startswith("/dashboard/"):
            name = unquote(route.removeprefix("/dashboard/"))
            target = (WEB / name).resolve()
            core_file = name in {
                "index.html",
                "app.js",
                "plans.js",
                "i18n.js",
                "style.css",
            }
            vendor_file = target.is_relative_to(
                (WEB / "vendor").resolve()
            ) and target.suffix in {".js", ".css", ".woff", ".woff2", ".ttf"}
            if (
                not target.is_file()
                or not target.is_relative_to(WEB.resolve())
                or not (core_file or vendor_file)
            ):
                self.send_error(404)
                return
            body = target.read_bytes()
            content_type = (
                mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            )
            if name == "index.html":
                content_type = "text/html"
                body = body.decode("utf-8").replace(
                    '<script src="./i18n.js',
                    '<script src="./test-bridge.js"></script><script src="./i18n.js',
                )
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        # Only this isolated preview blocks external resources; host policy is unchanged.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; font-src 'self'; connect-src 'self'",
        )
        self.end_headers()
        self.wfile.write(body.encode("utf-8") if isinstance(body, str) else body)

    def log_message(self, *_args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    server = HTTPServer(("127.0.0.1", args.port), Handler)
    print(f"ISOLATED_TEST_URL=http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
