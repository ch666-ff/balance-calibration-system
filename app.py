"""Offline HTTP application. Bind only to this PC."""
import argparse
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import storage as st

POOL = ThreadPoolExecutor(max_workers=1)
SESSIONS = {}
FAILURES = {}
SESSION_LOCK = threading.Lock()
BACKUP_LOCK = threading.Lock()
MAX_VIDEO = 2 * 1024**3
LOG = logging.getLogger("balance")


class Problem(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def account(data):
    uid = str(data.get("id","")).strip().lower()
    name = str(data.get("name","")).strip()
    role = data.get("role")
    card = str(data.get("card","")).strip().upper() or None
    password = str(data.get("password",""))
    if not re.fullmatch(r"[a-z0-9_-]{2,24}",uid) or not name or len(name) > 40 or role not in st.ROLES:
        raise Problem("账号需为2～24位字母、数字、下划线或短横线，并填写姓名和有效角色。")
    if role == "inspector" and (not card or not re.fullmatch(r"[A-Z0-9_-]{1,24}",card)):
        raise Problem("请填写检验人员卡编号，例如 JY01。")
    if not 10 <= len(password) <= 120:
        raise Problem("密码长度需为10～120个字符。")
    return uid,name,role,card if role=="inspector" else None,st.password_hash(password)


def lookup_job(db, uid):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (uid,)).fetchone()
    if not row:
        raise Problem("没有找到该任务",404)
    return row


def video_path(uid):
    return st.MEDIA / uid / "source.video"


def detect_order_warning(readings):
    """Warn without blocking when weighing timestamps differ from L1->L2->L3 order."""
    timed = [(r["seconds"], i // 3) for i, r in enumerate(readings) if r.get("seconds") is not None]
    if len(timed) < 2:
        return ""
    timed.sort(key=lambda item: item[0])
    groups = [group for _, group in timed]
    if groups != sorted(groups):
        return "视频实际称量顺序与记录表默认顺序（L1→L2→L3）不一致，系统已按砝码质量自动归组，请核对。"
    return ""


def run_job(uid):
    from recognition import analyze, evidence, VERSION
    try:
        with st.connection(True) as db:
            job = lookup_job(db,uid)
            owner = db.execute("SELECT id,name,card,active FROM users WHERE id=?",(job["owner"],)).fetchone()
            devices_list = st.devices(db)
            configs = {d["serial"].upper(): d for d in devices_list}
            configs.update({d["id"].upper(): d for d in devices_list})
            template = st.template(db)
            time_source = "人工确认录像拍摄时间"
            imp_row = db.execute("SELECT detail FROM audit WHERE action='导入视频' AND subject=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
            if imp_row:
                time_source = json.loads(imp_row["detail"]).get("time_source") or time_source
            db.execute("UPDATE jobs SET state='running',progress=5,error=NULL WHERE id=?",(uid,))
        if not owner["active"] or not owner["card"]:
            raise ValueError("检验人员账号已停用或无识别卡编号")
        def progress(n):
            with st.connection(True) as db:
                db.execute("UPDATE jobs SET progress=? WHERE id=?",(n,uid))
        device, groups, duration = analyze(video_path(uid),owner["card"],configs.get,progress)
        readings = []
        for i, group in enumerate(groups):
            for j in range(3):
                if j < len(group):
                    reading = group[j]
                    name = f'{i*3+j}-{round(reading["seconds"]*1000)}.jpg'
                    (video_path(uid).parent / name).write_bytes(evidence(video_path(uid),reading["seconds"]))
                    readings.append({**reading,"frame":name,"measured_at":st.measured_at(job["started"],reading["seconds"])})
                else:
                    readings.append({"value":"","unit":"","seconds":None,"measured_at":"",
                                     "source":"待核对","range":device["weights"][i]["range"],"frame":None})
        body = {"device":device,"template":template,"duration":duration,"readings":readings,
                "checks":{key:None for key in st.CHECKS},"remark":"无","engine":VERSION,
                "submitter":None,"reviewer":None,"time_source":time_source,
                "order_warning":detect_order_warning(readings)}
        with st.connection(True) as db:
            if not st.device_by_id(db, device["id"])["active"]:
                raise ValueError("分析期间天平档案已停用。恢复档案后可重新分析。")
            db.execute("INSERT INTO records(id,owner,device_id,body,started,status) VALUES (?,?,?,?,?,'draft')",
                       (uid,job["owner"],device["id"],st.dump(body),job["started"]))
            db.execute("UPDATE jobs SET state='ready',progress=100 WHERE id=?",(uid,))
            st.audit(db,job["owner"],"识别完成",uid,{"engine":VERSION,"candidates":sum(map(len,groups)),"device":device["id"]},actor_role="inspector")
    except Exception as exc:
        LOG.exception("Analysis failed for %s",uid)
        message = str(exc) if isinstance(exc, ValueError) else "分析失败，请查看运行日志或重新分析。"
        with st.connection(True) as db:
            db.execute("UPDATE jobs SET state='failed',error=? WHERE id=?",(message,uid))
            st.audit(db,job["owner"] if "job" in locals() else "system","识别失败",uid,{"reason":message},actor_role="inspector",result="失败",failure_reason=message)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    bind_host = "127.0.0.1"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        LOG.debug(fmt,*args)

    def reply(self, status, data, content_type="application/json; charset=utf-8", extra=None):
        if isinstance(data, (dict,list)):
            data = st.dump(data).encode()
        self.send_response(status)
        self.common_headers(content_type,len(data))
        for name,value in (extra or {}).items():
            self.send_header(name,value)
        self.end_headers()
        self.wfile.write(data)

    def common_headers(self, content_type, length):
        self.send_header("Content-Type",content_type)
        self.send_header("Content-Length",str(length))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Content-Security-Policy","default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; media-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Connection","close")
        self.close_connection = True

    def body(self):
        size = int(self.headers.get("Content-Length","0"))
        if not 0 < size <= 512_000:
            raise Problem("请求大小无效")
        if self.headers.get_content_type() != "application/json":
            raise Problem("请求格式无效")
        value = json.loads(self.rfile.read(size))
        if not isinstance(value,dict):
            raise Problem("请求内容无效")
        return value

    def token(self):
        cookie = SimpleCookie(self.headers.get("Cookie",""))
        return cookie["balance_session"].value if "balance_session" in cookie else ""

    def user(self, db, *roles):
        with SESSION_LOCK:
            session = SESSIONS.get(self.token())
        if not session or session[1] < time.monotonic():
            raise Problem("请先登录",401)
        person = db.execute("SELECT id,name,role,card,active FROM users WHERE id=?",(session[0],)).fetchone()
        if not person or not person["active"]:
            raise Problem("当前账号不可用",401)
        self._actor = person["id"]
        self._role = person["role"]
        if roles and person["role"] not in roles:
            raise Problem("当前角色无此操作权限",403)
        return dict(person)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def dispatch(self, method):
        self._actor = ""
        self._role = ""
        url_path = ""
        try:
            self.connection.settimeout(60)
            host = self.headers.get("Host","")
            bind_host = getattr(self.server, "bind_host", "127.0.0.1")
            port = self.server.server_port
            if bind_host == "127.0.0.1":
                if host not in {f"127.0.0.1:{port}",f"localhost:{port}"}:
                    raise Problem("请通过本机地址访问",403)
            elif not re.fullmatch(r"[A-Za-z0-9._-]+(?::\d+)?", host) or (":" in host and host.rsplit(":", 1)[1] != str(port)):
                raise Problem("请求主机头无效",403)
            if method=="POST":
                if self.headers.get("X-Balance-Request") != "1" or self.headers.get("Origin",f"http://{host}") != f"http://{host}":
                    raise Problem("请求来源无效",403)
            url = urlsplit(self.path)
            route = url.path
            url_path = route
            query = {k:v[0] for k,v in parse_qs(url.query).items()}
            if method=="GET" and route in {"/","/app.js","/style.css"}:
                name = "index.html" if route=="/" else route[1:]
                media = {"index.html":"text/html","app.js":"text/javascript","style.css":"text/css"}[name]
                return self.reply(200,(st.ROOT/"public"/name).read_bytes(),media+"; charset=utf-8")
            if route=="/api/upload" and method=="POST":
                return self.upload(query)
            with st.connection(method=="POST") as db:
                body = self.route(db, method, route, query)
                if method == "POST":
                    db.commit()
                if isinstance(body, tuple):
                    status,data,media,headers = body
                    return self.reply(status,data,media,headers)
                if body is not None:
                    return self.reply(200,body)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (Problem,ValueError,KeyError,TypeError,OverflowError) as error:
            message = str(error) if isinstance(error,ValueError) else "输入内容不完整或格式不正确"
            status_code = getattr(error,"status",400)
            if status_code == 403:
                try:
                    with st.connection(True) as err_db:
                        st.audit(err_db, self._actor or "anonymous", "越权拦截", url_path or self.path,
                                 {"method": method, "host": self.headers.get("Host", "")},
                                 actor_role=self._role, result="失败", failure_reason=message)
                except Exception:
                    LOG.exception("Failed to write 403 audit log")
            self.reply(status_code,{"error":message})
        except Exception:
            LOG.exception("Request error")
            self.reply(500,{"error":"处理失败，请查看日志。"})

    def route(self, db, method, route, query):
        if route=="/api/status" and method=="GET":
            try:
                person = self.user(db)
            except Problem:
                person = None
            return {"setup":not db.execute("SELECT 1 FROM users LIMIT 1").fetchone(),"user":person}
        if route=="/api/setup" and method=="POST":
            if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                raise Problem("管理员已初始化",409)
            details = account({**self.body(),"role":"admin"})
            db.execute("INSERT INTO users(id,name,role,card,password) VALUES (?,?,?,?,?)",details)
            st.audit(db,details[0],"初始化管理员",details[0],{"after":{"id":details[0],"role":"admin"}},actor_role="admin")
            return {"ok":True}
        if route=="/api/login" and method=="POST":
            data = self.body()
            uid = str(data.get("id","")).lower().strip()
            secret = str(data.get("password",""))
            with SESSION_LOCK:
                recent = [t for t in FAILURES.get(uid,[]) if time.monotonic()-t < 300]
                if len(recent) >= 5:
                    st.audit(db,uid or "unknown","登录失败",uid,result="失败",failure_reason="登录失败次数过多，已临时锁定")
                    db.commit()
                    raise Problem("登录失败次数过多，请5分钟后重试",429)
            row = db.execute("SELECT * FROM users WHERE id=? AND active=1",(uid,)).fetchone()
            if not row or len(secret)>120 or not st.password_matches(secret,row["password"]):
                with SESSION_LOCK:
                    FAILURES[uid] = recent + [time.monotonic()]
                reason_txt = "账号不存在或已停用" if not row else "密码错误"
                st.audit(db,uid or "unknown","登录失败",uid,actor_role=row["role"] if row else "",result="失败",failure_reason=reason_txt)
                db.commit()
                raise Problem("账号或密码有误",401)
            token = secrets.token_urlsafe(32)
            with SESSION_LOCK:
                SESSIONS.pop(self.token(),None)
                FAILURES.pop(uid,None)
                for expired in [key for key,entry in SESSIONS.items() if entry[1] < time.monotonic()]:
                    SESSIONS.pop(expired,None)
                SESSIONS[token] = (uid,time.monotonic()+8*3600)
            st.audit(db,uid,"登录成功",uid,actor_role=row["role"])
            return (200,{"ok":True},"application/json; charset=utf-8",
                    {"Set-Cookie":f"balance_session={token}; HttpOnly; SameSite=Strict; Path=/"})
        if route=="/api/logout" and method=="POST":
            with SESSION_LOCK:
                SESSIONS.pop(self.token(),None)
            return (200,{"ok":True},"application/json; charset=utf-8",
                    {"Set-Cookie":"balance_session=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/"})
        person = self.user(db)
        uid = person["id"]
        if route=="/api/users":
            self.user(db,"admin")
            if method=="GET":
                return [dict(r) for r in db.execute("SELECT id,name,role,card,active FROM users ORDER BY id")]
            details = account(self.body())
            if details[2] == "admin":
                raise Problem("此处仅可创建检验与复核账号")
            if db.execute("SELECT 1 FROM users WHERE id=? OR card=?",(details[0],details[3])).fetchone():
                raise Problem("账号或人员卡已存在",409)
            db.execute("INSERT INTO users(id,name,role,card,password) VALUES (?,?,?,?,?)",details)
            st.audit(db,uid,"新增账号",details[0],{"role":details[2],"card":details[3],"after":{"id":details[0],"name":details[1],"role":details[2],"card":details[3]}},actor_role="admin")
            return {"ok":True}
        if route=="/api/user-state" and method=="POST":
            self.user(db,"admin")
            data = self.body()
            target = db.execute("SELECT id,active FROM users WHERE id=? AND role!='admin'",(data["id"],)).fetchone()
            if not target or not isinstance(data["active"],bool):
                raise Problem("不能更改该账号")
            db.execute("UPDATE users SET active=? WHERE id=?",(data["active"],target["id"]))
            st.audit(db,uid,"账号状态变更",target["id"],{"before":bool(target["active"]),"after":data["active"]},actor_role="admin")
            return {"ok":True}
        if route=="/api/password" and method=="POST":
            data = self.body()
            row = db.execute("SELECT password FROM users WHERE id=?",(uid,)).fetchone()
            if len(str(data["old"])) > 120 or not st.password_matches(str(data["old"]),row["password"]):
                raise Problem("旧密码不正确")
            secret = str(data["new"])
            if not 10 <= len(secret) <= 120:
                raise Problem("密码长度需为10～120个字符。")
            db.execute("UPDATE users SET password=? WHERE id=?",(st.password_hash(secret),uid))
            with SESSION_LOCK:
                for key in [key for key,v in SESSIONS.items() if v[0]==uid and key!=self.token()]:
                    SESSIONS.pop(key,None)
            st.audit(db,uid,"修改密码",uid,actor_role=person["role"])
            return {"ok":True}
        if route=="/api/audit" and method=="GET":
            self.user(db,"admin")
            if query.get("paged") != "1":
                return [dict(r) for r in db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 500")]
            page = max(1, int(query.get("page", "1")))
            rules, args = [], []
            if query.get("actor"):
                rules.append("actor=?")
                args.append(query["actor"].strip().lower())
            if query.get("action"):
                rules.append("action=?")
                args.append(query["action"].strip())
            if query.get("result"):
                rules.append("json_extract(detail, '$.result')=?")
                args.append(query["result"].strip())
            clause = " WHERE " + " AND ".join(rules) if rules else ""
            count = db.execute("SELECT count(*) FROM audit" + clause, args).fetchone()[0]
            rows = [dict(r) for r in db.execute("SELECT * FROM audit" + clause + " ORDER BY id DESC LIMIT 50 OFFSET ?", [*args, (page - 1) * 50])]
            return {"rows": rows, "count": count, "page": page}
        if route=="/api/retention" and method=="GET":
            self.user(db,"admin")
            return self.retention_overview(db)
        if route=="/api/retention/cleanup" and method=="POST":
            self.user(db,"admin")
            return self.retention_cleanup(db, uid, self.body())
        if route=="/api/backup" and method=="POST":
            self.user(db,"admin")
            self.body()
            db.commit()
            from full_backup import create
            with BACKUP_LOCK:
                file = create()
            st.audit(db,uid,"手动备份",file.name,actor_role="admin")
            return {"file":file.name}
        if route=="/api/devices":
            if method=="GET":
                return st.devices(db)
            self.user(db,"reviewer")
            return self.save_device(db,uid,self.body())
        if route=="/api/device-state" and method=="POST":
            self.user(db,"reviewer")
            data = self.body()
            device = st.device_by_id(db, data["id"])
            if not device:
                raise Problem("没有找到天平档案",404)
            if type(data["active"]) is not bool:
                raise Problem("天平状态无效")
            if device["active"] != data["active"]:
                device["active"] = data["active"]
                db.execute("UPDATE devices SET config=? WHERE id=?", (st.dump(device),device["id"]))
                st.audit(db,uid,"恢复天平" if device["active"] else "停用天平",device["id"],{"before":{"active":not device["active"]},"after":{"active":device["active"]}},actor_role="reviewer")
            return {"ok":True}
        if route=="/api/template":
            self.user(db,"reviewer")
            if method=="GET":
                return st.template(db)
            data = self.body()
            changed = {"title":str(data["title"]).strip(),"footer":str(data.get("footer","")).strip()}
            if not 1 <= len(changed["title"]) <= 40 or len(changed["footer"])>160:
                raise Problem("标题需1～40字，页尾说明最多160字")
            previous = st.template(db)
            db.execute("UPDATE settings SET value=? WHERE id='template'",(st.dump(changed),))
            st.audit(db,uid,"模板更新","template",{"before":previous,"after":changed},actor_role="reviewer")
            return {"ok":True}
        if route=="/api/card" and method=="GET":
            code = query.get("code","")
            device = st.device_by_id(db,code[2:]) if re.fullmatch(r"T:[A-Z0-9_-]{1,24}",code) else None
            if not (person["card"] and code=="P:"+person["card"] or device and device["active"]):
                raise Problem("识别卡不可用",404)
            import qrcode
            stream = BytesIO()
            qrcode.make(code).save(stream,format="PNG")
            return (200,stream.getvalue(),"image/png",{})
        if route=="/api/jobs" and method=="GET":
            if person["role"]=="inspector":
                rows=db.execute("SELECT * FROM jobs WHERE owner=? ORDER BY created DESC",(uid,))
            else:
                rows=db.execute("SELECT * FROM jobs ORDER BY created DESC")
            return [dict(r) for r in rows]
        if route=="/api/retry" and method=="POST":
            self.user(db,"inspector")
            job=lookup_job(db,self.body()["id"])
            if job["owner"]!=uid or job["state"] not in {"failed","interrupted"}:
                raise Problem("该任务不能重新分析",409)
            db.execute("UPDATE jobs SET state='queued',progress=0,error=NULL WHERE id=?",(job["id"],))
            st.audit(db,uid,"重试分析",job["id"],{"before":{"state":job["state"]},"after":{"state":"queued"}},actor_role="inspector")
            db.commit()
            POOL.submit(run_job,job["id"])
            return {"ok":True}
        if route=="/api/records" and method=="GET":
            self.user(db,"inspector","reviewer")
            page = max(1,int(query.get("page","1")))
            clause,args = self.record_filter(query)
            count = db.execute("SELECT count(*) FROM records"+clause,args).fetchone()[0]
            records = [st.snapshot_row(r) for r in db.execute("SELECT * FROM records"+clause+
                       " ORDER BY started DESC,id LIMIT 50 OFFSET ?",[*args,(page-1)*50])]
            return {"records":records,"count":count,"page":page}
        if route=="/api/stats" and method=="GET":
            self.user(db,"inspector","reviewer")
            return self.stats(db,query)
        if route=="/api/export" and method=="GET":
            self.user(db,"reviewer")
            layout = query.get("layout", "daily")
            if layout not in ("daily", "weekly"):
                raise Problem("未知的记录表类型")
            records = self.filtered(db,{**query,"status":"reviewed"},501)
            if not records:
                raise Problem("没有符合条件的已复核记录",404)
            if len(records)>500:
                raise Problem("请缩小导出日期范围，每次最多500条")
            from reports import pdf
            output=pdf(records, layout)
            with st.connection(True) as writer:
                st.audit(writer,uid,"导出PDF",query.get("id",""),{"records":len(records),"layout":layout},actor_role="reviewer")
            return (200,output,"application/pdf",{"Content-Disposition":f'attachment; filename="balance-{layout}.pdf"'})
        match = re.fullmatch(r"/api/record/([a-f0-9]{32})(?:/(save|submit|review))?",route)
        if match:
            self.user(db,"inspector","reviewer")
            rid,action=match.groups()
            row = db.execute("SELECT * FROM records WHERE id=?",(rid,)).fetchone()
            if not row:
                raise Problem("没有找到记录",404)
            if method=="GET" and not action:
                return st.snapshot_row(row)
            if method=="POST" and action:
                return self.change_record(db,person,row,action,self.body())
        match=re.fullmatch(r"/api/media/([a-f0-9]{32})/(video|[0-8]-[0-9]+\.jpg)",route)
        if match and method=="GET":
            self.user(db,"inspector","reviewer")
            rid,name=match.groups()
            job=lookup_job(db,rid)
            if not db.execute("SELECT 1 FROM records WHERE id=?",(rid,)).fetchone():
                raise Problem("视频记录不可用",404)
            if name=="video":
                content_type = "video/mp4" if job["filename"].lower().endswith(".mp4") else "video/quicktime"
                self.stream_video(video_path(rid),content_type)
                return None
            evidence = video_path(rid).parent / name
            if not evidence.is_file():
                raise Problem("证据不存在",404)
            return (200,evidence.read_bytes(),"image/jpeg",{})
        raise Problem("没有找到该功能",404)

    def upload(self, query):
        with st.connection() as db:
            person=self.user(db,"inspector")
        size=int(self.headers.get("Content-Length","0"))
        filename=os.path.basename(query.get("name","").replace("\\","/"))
        if not 0<size<=MAX_VIDEO or not filename.lower().endswith((".mp4",".mov")) or len(filename)>200:
            raise Problem("请选择不超过2GB的 MP4 或 MOV 视频")
        try:
            started=datetime.fromisoformat(query["started"])
            if started.tzinfo is not None:
                started=started.astimezone()
            if not 2000 <= started.year <= 2100:
                raise ValueError()
        except (ValueError,KeyError):
            raise Problem("请根据视频拍摄信息确认开始时间")
        ts_kind = query.get("time_source", "")
        time_source_label = {
            "container": "视频容器创建时间（人工确认）",
            "adjusted_end": "容器时间扣减录像时长推算（人工确认）",
            "filename": "文件名拍摄时间（人工确认）",
            "manual": "人工手工填写",
        }.get(ts_kind, "人工确认录像拍摄时间")
        rid=secrets.token_hex(16)
        video=video_path(rid)
        video.parent.mkdir()
        digest=hashlib.sha256()
        registered=False
        try:
            with video.open("wb") as handle:
                remaining=size
                while remaining:
                    chunk=self.rfile.read(min(1024*1024,remaining))
                    if not chunk:
                        raise Problem("视频上传中断，请重新选择")
                    handle.write(chunk)
                    digest.update(chunk)
                    remaining-=len(chunk)
            with st.connection(True) as db:
                duplicate=db.execute("SELECT id FROM jobs WHERE owner=? AND sha256=?",(person["id"],digest.hexdigest())).fetchone()
                if duplicate:
                    raise Problem("该视频已登记，请查看任务列表或重试原任务",409)
                db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,'queued',0,NULL,?)",
                           (rid,person["id"],filename,digest.hexdigest(),started.isoformat(timespec="seconds"),st.now()))
                st.audit(db,person["id"],"导入视频",rid,{"file":filename,"sha256":digest.hexdigest(),"time_source":time_source_label},actor_role="inspector")
            registered=True
        finally:
            if not registered:
                shutil.rmtree(video.parent)
        POOL.submit(run_job,rid)
        return self.reply(202,{"id":rid})

    def stream_video(self, file, content_type):
        if not file.is_file():
            raise Problem("原视频不存在",404)
        size=file.stat().st_size
        start,end=0,size-1
        header=self.headers.get("Range","")
        if header:
            match=re.fullmatch(r"bytes=(\d+)-(\d*)",header)
            suffix=re.fullmatch(r"bytes=-(\d+)",header)
            if match:
                start=int(match[1])
                end=min(end,int(match[2])) if match[2] else end
            elif suffix:
                start=max(0,size-int(suffix[1]))
            else:
                start=size
            if not 0<=start<=end<size:
                return self.reply(416,b"",content_type,{"Content-Range":f"bytes */{size}"})
        self.send_response(206 if header else 200)
        self.common_headers(content_type,end-start+1)
        self.send_header("Accept-Ranges","bytes")
        if header:
            self.send_header("Content-Range",f"bytes {start}-{end}/{size}")
        self.end_headers()
        with file.open("rb") as handle:
            handle.seek(start)
            remaining=end-start+1
            while remaining:
                chunk=handle.read(min(1024*1024,remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining-=len(chunk)

    def save_device(self, db, uid, data):
        device_id=str(data["id"]).upper().strip()
        if not re.fullmatch(r"[A-Z0-9_-]{1,24}",device_id):
            raise Problem("天平编号格式有误")
        previous=st.device_by_id(db,device_id)
        device={"id":device_id, "active":previous["active"] if previous else True}
        for key in ("name","serial","location","weight_box"):
            device[key]=str(data[key]).strip()
            if not 1<=len(device[key])<=60:
                raise Problem("档案必填字段需为1～60字")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", device["serial"]):
            raise Problem("天平唯一号需为1～20位字母或数字")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,10}", device["weight_box"]):
            raise Problem("砝码盒唯一号需为1～10位字母或数字")
        if data["unit"] not in ("g","mg"):
            raise Problem("请选择 g 或 mg")
        device["unit"]=data["unit"]
        device["internal_mode"]=str(data.get("internal_mode","手动触发")).strip()
        if device["internal_mode"] not in ("自动触发", "手动触发", "NA"):
            raise Problem("内部校正方式应为 自动触发、手动触发 或 NA")
        default_mode = previous.get("display_mode") if previous else ("lcd_f002" if device["serial"] == "SJS2605002" else "auto")
        device["display_mode"] = str(data.get("display_mode") or default_mode).strip()
        if device["display_mode"] not in ("auto", "ocr", "lcd_f002", "lcd_black"):
            raise Problem("屏幕识别模式无效")
        device["tolerance"]=st.display_decimal(st.dec(data["tolerance"],Decimal("0.0001"),Decimal("10")))
        for field in ("roi", "portrait_roi"):
            region = data.get(field, previous[field] if previous else None)
            if field == "portrait_roi" and region is None:
                device[field] = None
                continue
            roi = [float(v) for v in region]
            if len(roi)!=4 or not all(0 <= v <= 1 for v in roi) or roi[2]<.03 or roi[3]<.02 or roi[0]+roi[2]>1 or roi[1]+roi[3]>1:
                raise Problem("显示屏区域超出画面范围")
            device[field] = roi
        device["stable_seconds"] = float(st.dec(data.get("stable_seconds", previous["stable_seconds"] if previous else 2),
                                                Decimal("1"), Decimal("3")))
        if len(data["ranges"]) not in (1,2) or len(data["weights"])!=3:
            raise Problem("请设置1或2个量程和3个砝码")
        device["ranges"]=[{"max":st.display_decimal(st.dec(r["max"],Decimal(".001"))),
                           "resolution_mg":st.display_decimal(st.dec(r["resolution_mg"],Decimal(".00001")))} for r in data["ranges"]]
        ranges={r["max"] for r in device["ranges"]}
        if len(ranges)!=len(device["ranges"]):
            raise Problem("两个量程应不同")
        device["weights"]=[]
        for weight in data["weights"]:
            mass=st.dec(weight["g"],Decimal(".001"))
            limit=st.display_decimal(st.dec(weight["range"],mass))
            if limit not in ranges:
                raise Problem("砝码应关联已设置且不小于砝码质量的量程")
            device["weights"].append({"g":st.display_decimal(mass),"range":limit})
        if len({w["g"] for w in device["weights"]})!=3:
            raise Problem("3个砝码的标称重量应不同")
        db.execute("INSERT INTO devices VALUES (?,?) ON CONFLICT(id) DO UPDATE SET config=excluded.config",
                   (device_id,st.dump(device)))
        st.audit(db,uid,"档案更新",device_id,{"before":previous,"after":device},actor_role="reviewer")
        return {"ok":True}

    @staticmethod
    def validate_reading_ranges(body):
        device = body["device"]
        ranges = {Decimal(item["max"]) for item in device["ranges"]}
        for index, reading in enumerate(body["readings"]):
            capacity = Decimal(reading["range"])
            nominal = Decimal(device["weights"][index // 3]["g"])
            grams = Decimal(reading["value"]) / (1000 if reading["unit"] == "mg" else 1)
            if capacity not in ranges or max(nominal, grams) > capacity:
                raise Problem(f"第 {index + 1} 项的砝码标称质量或示值超过所选量程，请核对原视频并修正")

    def change_record(self,db,person,row,action,data):
        current=st.snapshot_row(row)
        if current["status"]=="reviewed" or data["revision"]!=current["revision"]:
            raise Problem("记录已锁定或已更新，请刷新后查看",409)
        actor=person["id"]
        if action=="review":
            self.user(db,"reviewer")
            if current["status"]!="submitted" or actor==row["owner"]:
                raise Problem("只有待复核记录可由另一名复核人员确认",409)
            body=json.loads(row["body"])
            self.validate_reading_ranges(body)
            body["reviewer"]={"id":actor,"name":person["name"],"time":st.now()}
            status="reviewed"
            detail={"before":{"status":"submitted"},"after":{"status":"reviewed","reviewer":body["reviewer"]}}
        else:
            self.user(db,"inspector")
            if actor!=row["owner"]:
                raise Problem("仅记录所属检验人员可以更改",403)
            body=json.loads(row["body"])
            previous=json.loads(row["body"])
            inputs=data["readings"]
            if len(inputs)!=9:
                raise Problem("记录应包含9个读数位置")
            changed=[]
            for i,entry in enumerate(inputs):
                value=str(entry["value"]).strip()
                if value:
                    st.dec(value,Decimal("0"))
                unit=entry["unit"]
                if unit not in ("","g","mg"):
                    raise Problem("读数单位应为 g 或 mg，待确认时可留空")
                seconds=entry["seconds"]
                if seconds is not None:
                    seconds=round(float(seconds),3)
                    if not 0<=seconds<body["duration"]:
                        raise Problem("视频时间点超出时长")
                selected_range=st.display_decimal(st.dec(entry["range"]))
                allowed_ranges={v["max"] for v in body["device"]["ranges"]}
                if selected_range not in allowed_ranges:
                    raise Problem("请选择档案中已有的量程")
                original=body["readings"][i]
                reading={"value":value,"unit":unit,"seconds":seconds,"range":selected_range}
                if any(original[k]!=v for k,v in reading.items()):
                    frame=original["frame"]
                    if seconds != original["seconds"]:
                        frame=None
                        if seconds is not None:
                            from recognition import evidence
                            frame=f"{i}-{round(seconds*1000)}.jpg"
                            file=video_path(row["id"]).parent / frame
                            if not file.exists():
                                file.write_bytes(evidence(video_path(row["id"]),seconds))
                    body["readings"][i]={**reading,"source":"人工核对","frame":frame,"measured_at":st.measured_at(row["started"],seconds)}
                    changed.append(i+1)
                elif not original.get("measured_at"):
                    original["measured_at"] = st.measured_at(row["started"], seconds)
            body["order_warning"] = detect_order_warning(body["readings"])
            checks = {k:data["checks"].get(k) for k in st.CHECKS}
            if any(v is not None and type(v) is not bool and not (k == "internal" and v == "na")
                   for k, v in checks.items()):
                raise Problem("状态确认项无效")
            body["checks"]=checks
            body["remark"]=str(data.get("remark","")).strip() or "无"
            if len(body["remark"]) > 240:
                raise Problem("备注最多240字")
            reason=str(data.get("reason","")).strip()
            if (changed or row["status"]=="submitted") and not 1<=len(reason)<=240:
                raise Problem("修改读数、证据、量程或待复核记录时须填写原因")
            status=row["status"]
            if action=="save" and status=="submitted":
                # Editing a submitted record without re-submitting moves it back to draft to prevent premature review lock.
                status="draft"
                body["submitter"]=None
            if action=="submit":
                if any(not r["value"] or not r["unit"] or r["seconds"] is None or not r["frame"]
                       for r in body["readings"]) or any(v is None for v in checks.values()):
                    raise Problem("提交前须确认全部9个读数、原单位及证据时间点，并逐项确认设备状态")
                if len({r["seconds"] for r in body["readings"]})!=9:
                    raise Problem("9次称量需要对应不同的证据时间点")
                self.validate_reading_ranges(body)
                status="submitted"
                body["submitter"]={"id":actor,"name":person["name"],"time":st.now()}
            detail={"reason":reason,"changed_positions":changed,"status_before":row["status"],"status_after":status,"before":previous,"after":body}
        db.execute("UPDATE records SET body=?,status=?,revision=revision+1 WHERE id=?",
                   (st.dump(body),status,row["id"]))
        st.audit(db,actor,{"save":"保存修改","submit":"提交复核","review":"复核锁定"}[action],row["id"],detail,actor_role=person["role"])
        return {"ok":True}

    @staticmethod
    def record_filter(query):
        columns={"device":"device_id","id":"id","status":"status"}
        rules, args=[],[]
        for key,column in columns.items():
            if query.get(key):
                rules.append(f"{column}=?")
                args.append(query[key])
        for key,rule in [("from","started>=?"),("to","started<?")]:
            if query.get(key):
                day = datetime.strptime(query[key],"%Y-%m-%d")
                rules.append(rule)
                args.append((day + timedelta(days=key=="to")).date().isoformat())
        clause=" WHERE "+" AND ".join(rules) if rules else ""
        return clause,args

    def filtered(self, db, query, limit=-1):
        clause,args = self.record_filter(query)
        return [st.snapshot_row(r) for r in db.execute("SELECT * FROM records"+clause+
                " ORDER BY started DESC,id LIMIT ?",[*args,limit])]

    @staticmethod
    def _is_expired_3y(started_iso, now=None):
        dt = datetime.fromisoformat(started_iso)
        local_now = now or datetime.now().astimezone()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=local_now.tzinfo)
        year = dt.year + 3
        if dt.month == 2 and dt.day == 29:
            anniversary = dt.replace(year=year, month=3, day=1)
        else:
            anniversary = dt.replace(year=year)
        return local_now >= anniversary

    @staticmethod
    def _retention_log(db):
        row = db.execute("SELECT value FROM settings WHERE id='retention_cleanups'").fetchone()
        return json.loads(row[0]) if row else []

    def retention_overview(self, db):
        cleanups = self._retention_log(db)
        states = {entry["id"]: entry.get("state", "complete") for entry in cleanups}
        eligible = []
        for row in db.execute("SELECT r.id,r.device_id,r.owner,r.started,r.status,j.created "
                              "FROM records r JOIN jobs j ON r.id=j.id "
                              "WHERE r.status='reviewed' ORDER BY r.started,r.id"):
            if not all(self._is_expired_3y(row[field]) for field in ("started","created")):
                continue
            vid = video_path(row["id"])
            eligible.append({
                "id": row["id"], "device": row["device_id"], "owner": row["owner"],
                "started": row["started"], "status": row["status"],
                "video_exists": vid.is_file(), "archived": states.get(row["id"]) == "complete",
                "pending": states.get(row["id"]) == "pending",
            })
        return {"retention_years": 3, "eligible": eligible, "cleanups": cleanups}

    def retention_cleanup(self, db, uid, data):
        rid = str(data.get("id", "")).strip().lower()
        approver = str(data.get("approver", "")).strip()
        approval_no = str(data.get("approval_no", "")).strip()
        reason = str(data.get("reason", "")).strip()
        if not re.fullmatch(r"[a-f0-9]{32}", rid):
            raise Problem("记录编号无效")
        if not 1 <= len(approver) <= 40 or not 1 <= len(approval_no) <= 60 or not 1 <= len(reason) <= 240:
            raise Problem("请填写审批人、审批单号和清理原因")
        row = db.execute("SELECT r.*,j.created FROM records r JOIN jobs j ON r.id=j.id WHERE r.id=?", (rid,)).fetchone()
        if not row:
            raise Problem("没有找到该记录", 404)
        if row["status"] != "reviewed":
            raise Problem("只有已复核锁定的记录可归档清理")
        if not all(self._is_expired_3y(row[field]) for field in ("started","created")):
            raise Problem("保存未满3年，禁止清理")
        cleanups = self._retention_log(db)
        entry = next((e for e in cleanups if e["id"] == rid), None)
        if entry and entry.get("state") != "pending":
            raise Problem("该记录已完成到期归档清理", 409)
        vid = video_path(rid)
        archive_file = st.ARCHIVES / f"{rid}-archive.json"
        if entry is None:
            entry = {
                "id": rid, "device": row["device_id"], "started": row["started"],
                "approver": approver, "approval_no": approval_no, "reason": reason,
                "operator": uid, "time": st.now(), "archive_file": archive_file.name,
                "state": "pending", "had_video": vid.is_file(),
            }
            temporary = archive_file.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(st.dump({**entry, "record": st.snapshot_row(row)}))
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(archive_file)
            cleanups.insert(0, entry)
            db.execute("INSERT INTO settings VALUES ('retention_cleanups',?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                       (st.dump(cleanups),))
            st.audit(db, uid, "到期清理审批登记", rid, entry, actor_role="admin")
            db.commit()
            db.execute("BEGIN IMMEDIATE")
            cleanups = self._retention_log(db)
            entry = next(e for e in cleanups if e["id"] == rid)
        if entry["state"] == "complete":
            return {"ok": True, "archive_file": archive_file.name}
        if not archive_file.is_file():
            raise Problem("归档文件缺失，请先恢复归档文件再继续清理")
        saved = json.loads(archive_file.read_text(encoding="utf-8"))
        if saved["record"]["id"] != rid or saved["approval_no"] != entry["approval_no"]:
            raise Problem("归档记录与审批台账不一致")
        vid.unlink(missing_ok=True)
        entry["state"] = "complete"
        entry["completed_at"] = st.now()
        db.execute("UPDATE settings SET value=? WHERE id='retention_cleanups'", (st.dump(cleanups),))
        st.audit(db, uid, "到期归档清理", rid, {
            "approver": entry["approver"], "approval_no": entry["approval_no"], "reason": entry["reason"],
            "archive_file": archive_file.name,
            "before": {"video_exists": entry["had_video"]},
            "after": {"video_exists": False, "archived": True},
        }, actor_role="admin")
        return {"ok": True, "archive_file": archive_file.name}

    def stats(self,db,query):
        records=self.filtered(db,{**query,"status":"reviewed"})
        weeks={}
        for row in records:
            d=datetime.fromisoformat(row["started"]).isocalendar()
            key=f"{d.year}年第{d.week:02}周"
            counter=weeks.setdefault(key,{"week":key,"total":0,"pass":0,"fail":0})
            counter["total"]+=1
            counter[row["decision"]]+=1
        return {"weeks":list(weeks.values()),"history":[{
            "id":r["id"],"started":r["started"],"device":r["device"]["id"],
            "weights":r["device"]["weights"],"results":r["results"],
            "shown":[{"value":v["value"],"unit":v["unit"]} for v in r["readings"]]} for r in records]}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--host",default="127.0.0.1")
    parser.add_argument("--port",type=int,default=8765)
    parser.add_argument("--no-browser",action="store_true")
    parser.add_argument("--restore-backup",type=Path)
    parser.add_argument("--restore-to",type=Path)
    args=parser.parse_args()
    from full_backup import create, restore
    if args.restore_backup or args.restore_to:
        if not (args.restore_backup and args.restore_to):
            parser.error("--restore-backup 与 --restore-to 须同时提供")
        restore(args.restore_backup, args.restore_to)
        print(f"备份已校验并恢复到 {args.restore_to.resolve()}。")
        return
    with Server((args.host,args.port),Handler) as server:
        server.bind_host = args.host
        st.initialize()
        logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s",
                            handlers=[logging.FileHandler(st.DATA/"run.log",encoding="utf-8"),logging.StreamHandler()])
        stop=threading.Event()
        def backup_loop():
            while not stop.is_set():
                try:
                    with BACKUP_LOCK:
                        st.backup()
                        create(daily=True)
                except Exception:
                    LOG.exception("Daily backup failed")
                stop.wait(1800)
        threading.Thread(target=backup_loop,daemon=True).start()
        display_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
        url=f"http://{display_host}:{server.server_port}"
        print(f"电子天平校验系统  {url}\n关闭窗口前请确认视频任务已经完成。",flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            POOL.shutdown(wait=True)


if __name__=="__main__":
    main()
