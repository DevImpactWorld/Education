"""Education local-only server (Python 3.10+, standard library only)."""
from __future__ import annotations
import base64, hashlib, hmac, json, mimetypes, os, re, secrets, sqlite3, threading, time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT=Path(__file__).resolve().parent
DATA=Path(os.environ.get("LOCALAPPDATA",str(Path.home())))/"Education"
DB=DATA/"education.sqlite3"; FILES=DATA/"files"; BACKUPS=DATA/"backups"
HOST="127.0.0.1"; PORT=int(os.environ.get("EDUCATION_PORT","8765")); MAX_BODY=1_048_576
ROUNDS=310_000; sessions={}; lock=threading.Lock()

def dbopen():
    c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON"); c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=10000"); return c

def initialize():
    DATA.mkdir(parents=True,exist_ok=True); FILES.mkdir(exist_ok=True); BACKUPS.mkdir(exist_ok=True)
    with dbopen() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS admin(id INTEGER PRIMARY KEY CHECK(id=1),username TEXT NOT NULL UNIQUE,password_hash TEXT NOT NULL,password_salt TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS subjects(id TEXT PRIMARY KEY,name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 100),description TEXT NOT NULL DEFAULT '',icon TEXT NOT NULL DEFAULT '▤',color TEXT NOT NULL DEFAULT '#eef1ff',created_at TEXT NOT NULL,updated_at TEXT NOT NULL,cover_url TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS lessons(id TEXT PRIMARY KEY,subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE RESTRICT,title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 160),summary TEXT NOT NULL DEFAULT '',body TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','published','archived')),created_at TEXT NOT NULL,updated_at TEXT NOT NULL,cover_url TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS lessons_subject_idx ON lessons(subject_id);
        CREATE INDEX IF NOT EXISTS lessons_status_idx ON lessons(status);
        CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY,kind TEXT NOT NULL CHECK(kind IN ('students','exams','attendance','notes','support','ideas','videos')),title TEXT NOT NULL,details TEXT NOT NULL DEFAULT '',data_json TEXT NOT NULL DEFAULT '{}',created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS records_kind_idx ON records(kind,updated_at);
        CREATE TABLE IF NOT EXISTS student_profiles(student_id TEXT PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,profile_json TEXT NOT NULL DEFAULT '{}',updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS student_events(id TEXT PRIMARY KEY,student_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,event_type TEXT NOT NULL CHECK(event_type IN ('attendance','exam','note','support','skill','behavior','communication')),title TEXT NOT NULL,event_date TEXT NOT NULL,details TEXT NOT NULL DEFAULT '',event_json TEXT NOT NULL DEFAULT '{}',created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS student_events_student_date_idx ON student_events(student_id,event_date DESC,created_at DESC);
        CREATE TABLE IF NOT EXISTS school_levels(id TEXT PRIMARY KEY,label TEXT NOT NULL,sort_order INTEGER NOT NULL,active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS school_sections(id TEXT PRIMARY KEY,level_id TEXT NOT NULL REFERENCES school_levels(id) ON DELETE CASCADE,label TEXT NOT NULL,sort_order INTEGER NOT NULL,active INTEGER NOT NULL DEFAULT 1,UNIQUE(level_id,label));
        CREATE TABLE IF NOT EXISTS hidden_section_subjects(section_id TEXT NOT NULL REFERENCES school_sections(id) ON DELETE CASCADE,subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,created_at TEXT NOT NULL,PRIMARY KEY(section_id,subject_id));
        """)
        # Additive migrations preserve all existing local records.
        lesson_columns={row["name"] for row in c.execute("PRAGMA table_info(lessons)")}
        subject_columns={row["name"] for row in c.execute("PRAGMA table_info(subjects)")}
        if "cover_url" not in subject_columns: c.execute("ALTER TABLE subjects ADD COLUMN cover_url TEXT NOT NULL DEFAULT ''")
        if "cover_url" not in lesson_columns: c.execute("ALTER TABLE lessons ADD COLUMN cover_url TEXT NOT NULL DEFAULT ''")
        if "grade_id" not in lesson_columns: c.execute("ALTER TABLE lessons ADD COLUMN grade_id TEXT")
        if "section_id" not in lesson_columns: c.execute("ALTER TABLE lessons ADD COLUMN section_id TEXT")
        c.execute("INSERT OR IGNORE INTO student_profiles(student_id,profile_json,updated_at) SELECT id,data_json,updated_at FROM records WHERE kind='students'")
        legacy_rows=c.execute("SELECT * FROM records WHERE kind IN ('attendance','notes','exams')").fetchall()
        for legacy in legacy_rows:
            legacy_data=json.loads(legacy["data_json"] or "{}")
            student_id=str(legacy_data.get("studentId","")).strip()
            student_name=str(legacy_data.get("student","")).strip()
            student=c.execute("SELECT id FROM records WHERE kind='students' AND id=?",(student_id,)).fetchone() if student_id else None
            if not student and student_name:
                matches=c.execute("SELECT id FROM records WHERE kind='students' AND lower(title)=lower(?)",(student_name,)).fetchall()
                if len(matches)==1: student=matches[0]
            if not student: continue
            event_type={"attendance":"attendance","notes":"note","exams":"exam"}.get(legacy["kind"])
            if event_type=="exam" and (legacy_data.get("score") in (None,"") or legacy_data.get("max_score") in (None,"")): continue
            event_data=dict(legacy_data)
            if "max_score" in event_data: event_data["maxScore"]=event_data.get("max_score")
            event_date=str(event_data.get("date") or legacy["created_at"] or legacy["updated_at"])[:10]
            c.execute("INSERT OR IGNORE INTO student_events(id,student_id,event_type,title,event_date,details,event_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",("legacy-"+legacy["id"],student["id"],event_type,legacy["title"],event_date,legacy["details"],json.dumps(event_data,ensure_ascii=False),legacy["created_at"],legacy["updated_at"]))
        levels=[("grade-1","السنة الأولى ابتدائي",1),("grade-2","السنة الثانية ابتدائي",2),("grade-3","السنة الثالثة ابتدائي",3),("grade-4","السنة الرابعة ابتدائي",4),("grade-5","السنة الخامسة ابتدائي",5),("grade-6","السنة السادسة ابتدائي",6)]
        sections=("أ","ب","ج","د","ه")
        for level_id,label,order in levels:
            c.execute("INSERT OR IGNORE INTO school_levels(id,label,sort_order,active) VALUES(?,?,?,1)",(level_id,label,order))
            for index,section in enumerate(sections,1):
                c.execute("INSERT OR IGNORE INTO school_sections(id,level_id,label,sort_order,active) VALUES(?,?,?,?,1)",(level_id+"-"+str(index),level_id,section,index))
            c.execute("UPDATE school_sections SET label='ه' WHERE id=? AND label='هـ'",(level_id+"-5",))

def has_admin():
    with dbopen() as c: return c.execute("SELECT 1 FROM admin WHERE id=1").fetchone() is not None

def digest(p,s): return hashlib.pbkdf2_hmac("sha256",p.encode(),s,ROUNDS).hex()

def html(title,body):
    return ("""<!doctype html><html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><meta name=referrer content=no-referrer><title>Education — %s</title><style>*{box-sizing:border-box}body{margin:0;background:#f3f5fa;color:#17233c;font:15px Tahoma,Arial;min-height:100vh;display:grid;place-items:center;padding:20px}main{width:min(440px,100%%);background:white;border:1px solid #e5e9f1;border-radius:18px;padding:28px;box-shadow:0 18px 55px #17233c12}h1{font-size:22px;margin:0 0 10px}p{color:#68748b;line-height:1.8;font-size:13px}label{display:block;font-size:13px;margin:16px 0 7px}input{width:100%%;padding:12px;border:1px solid #dce2ed;border-radius:9px;font:inherit}button{margin-top:20px;width:100%%;padding:13px;border:0;border-radius:9px;background:#4569e8;color:white;font:inherit;font-weight:bold;cursor:pointer}.error{color:#b42318;min-height:20px}small{display:block;color:#77839a;line-height:1.8;margin-top:15px}</style><main><h1>Education</h1>%s</main></html>"""%(title,body)).encode()

class Handler(BaseHTTPRequestHandler):
    server_version="EducationLocal/1.0"
    def log_message(self,fmt,*args): print("[Education] "+(fmt%args).split("?")[0])
    def send_data(self,status,data,kind="application/json; charset=utf-8",extra=None):
        self.send_response(status); self.send_header("Content-Type",kind); self.send_header("Content-Length",str(len(data)))
        self.send_header("X-Content-Type-Options","nosniff"); self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Cache-Control","no-store")
        self.send_header("Content-Security-Policy","default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
        for k,v in (extra or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(data)
    def reply(self,status,obj,extra=None): self.send_data(status,json.dumps(obj,ensure_ascii=False).encode(),extra=extra)
    def body(self):
        n=int(self.headers.get("Content-Length","0"))
        if n<0 or n>MAX_BODY: raise ValueError("حجم الطلب أكبر من الحد المسموح")
        x=json.loads((self.rfile.read(n) if n else b"{}").decode())
        if not isinstance(x,dict): raise ValueError("صيغة البيانات غير صحيحة")
        return x
    def current(self):
        c=SimpleCookie(self.headers.get("Cookie","")); m=c.get("education_session")
        if not m:return None
        with lock:
            x=sessions.get(m.value)
            if not x:return None
            if x[0]<time.time(): sessions.pop(m.value,None); return None
            sessions[m.value]=(time.time()+28800,x[1]); return m.value,x[1]
    def authorized(self):
        x=self.current()
        if not x:self.reply(401,{"error":"يلزم تسجيل دخول المسؤول"});return False
        if self.command not in ("GET","HEAD"):
            origin=self.headers.get("Origin")
            if origin and origin not in (f"http://{HOST}:{PORT}",f"http://localhost:{PORT}"):
                self.reply(403,{"error":"مصدر الطلب غير مسموح"});return False
            if not hmac.compare_digest(self.headers.get("X-CSRF-Token",""),x[1]):
                self.reply(403,{"error":"رمز حماية الطلب غير صالح"});return False
        return True
    def new_session(self):
        token,csrf=secrets.token_urlsafe(32),secrets.token_urlsafe(24)
        with lock:sessions[token]=(time.time()+28800,csrf)
        self.reply(200,{"ok":True},{"Set-Cookie":f"education_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800"})
    def get_query(self,key):
        from urllib.parse import parse_qs
        return parse_qs(urlparse(self.path).query).get(key,[""])[0]
    def do_GET(self):
        path=urlparse(self.path).path
        if path=="/api/health": self.reply(200,{"ok":True,"storage":"sqlite","localOnly":True});return
        if path.startswith("/covers/"):
            name=path.rsplit("/",1)[-1]
            if not re.fullmatch(r"[0-9a-f]{32}\.jpg",name): self.reply(404,{"error":"الصورة غير موجودة"});return
            f=FILES/name
            if not f.is_file(): self.reply(404,{"error":"الصورة غير موجودة"});return
            self.send_data(200,f.read_bytes(),"image/jpeg");return
        if path=="/api/auth/status": self.reply(200,{"configured":has_admin(),"authenticated":self.current() is not None});return
        if path in ("/public","/public.html"):
            f=ROOT/"public.html"
            if f.is_file(): self.send_data(200,f.read_bytes(),"text/html; charset=utf-8")
            else: self.reply(404,{"error":"واجهة الزوار غير موجودة"})
            return
        if path=="/api/public/catalog":
            with dbopen() as c:
                subject_rows=c.execute("SELECT * FROM subjects ORDER BY name COLLATE NOCASE").fetchall()
                lesson_rows=c.execute("""SELECT l.*,s.name AS subject_name FROM lessons l LEFT JOIN subjects s ON s.id=l.subject_id ORDER BY l.updated_at DESC""").fetchall()
                record_rows=c.execute("SELECT * FROM records ORDER BY kind,updated_at DESC").fetchall()
                student_rows=c.execute("""SELECT r.id,r.title,r.details,r.created_at,r.updated_at,p.profile_json FROM records r LEFT JOIN student_profiles p ON p.student_id=r.id WHERE r.kind='students' ORDER BY r.title COLLATE NOCASE""").fetchall()
                event_rows=c.execute("""SELECT e.*,r.title AS student_name FROM student_events e JOIN records r ON r.id=e.student_id WHERE r.kind='students' ORDER BY e.event_date DESC,e.created_at DESC""").fetchall()
                level_rows=c.execute("SELECT id,label,sort_order,active FROM school_levels ORDER BY sort_order").fetchall()
                section_rows=c.execute("SELECT id,level_id,label,sort_order,active FROM school_sections ORDER BY level_id,sort_order").fetchall()
                hidden_subject_rows=c.execute("SELECT section_id,subject_id FROM hidden_section_subjects ORDER BY section_id,subject_id").fetchall()
            subjects=[{"id":r["id"],"name":r["name"],"description":r["description"],"icon":r["icon"],"coverUrl":r["cover_url"],"updatedAt":r["updated_at"]} for r in subject_rows]
            lessons=[{"id":r["id"],"subjectId":r["subject_id"],"subjectName":r["subject_name"] or "بدون مادة","title":r["title"],"summary":r["summary"],"body":r["body"],"status":r["status"],"gradeId":r["grade_id"],"sectionId":r["section_id"],"coverUrl":r["cover_url"],"updatedAt":r["updated_at"]} for r in lesson_rows]
            records=[{"id":r["id"],"kind":r["kind"],"title":r["title"],"details":r["details"],"data":json.loads(r["data_json"]),"createdAt":r["created_at"],"updatedAt":r["updated_at"]} for r in record_rows]
            events_by_student={}
            for event in event_rows:
                events_by_student.setdefault(event["student_id"],[]).append({"id":event["id"],"type":event["event_type"],"title":event["title"],"date":event["event_date"],"details":event["details"],"data":json.loads(event["event_json"]),"createdAt":event["created_at"],"updatedAt":event["updated_at"]})
            students=[{"id":r["id"],"name":r["title"],"details":r["details"],"createdAt":r["created_at"],"updatedAt":r["updated_at"],"profile":json.loads(r["profile_json"] or "{}"),"events":events_by_student.get(r["id"],[])} for r in student_rows]
            school_structure={"levels":[dict(x) for x in level_rows],"sections":[dict(x) for x in section_rows],"hiddenSubjects":[{"sectionId":x["section_id"],"subjectId":x["subject_id"]} for x in hidden_subject_rows]}
            self.reply(200,{"subjects":subjects,"lessons":lessons,"records":records,"students":students,"schoolStructure":school_structure,"readOnly":True});return
        if path in ("/","/index.html"):
            if not has_admin():
                self.send_data(200,html("إعداد المسؤول","""<p>أنشئ حساب المسؤول الأول. لا تُنشأ حسابات للطلاب.</p><form id=f><label>اسم المستخدم</label><input name=username required minlength=3 maxlength=40><label>كلمة المرور (12 حرفاً على الأقل)</label><input name=password type=password required minlength=12><label>تأكيد كلمة المرور</label><input name=confirm type=password required minlength=12><div class=error id=e></div><button>إنشاء المسؤول</button></form><small>تُحفظ البيانات على هذا الحاسوب فقط.</small><script>f.onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(f));if(d.password!==d.confirm){document.querySelector('#e').textContent='كلمتا المرور غير متطابقتين';return}let r=await fetch('/api/auth/setup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)}),j=await r.json();if(r.ok)location.reload();else document.querySelector('#e').textContent=j.error}</script>""")," text/html; charset=utf-8".strip());return
            if not self.current():
                self.send_data(200,html("تسجيل الدخول","""<p>سجّل الدخول إلى مساحة الإدارة المحلية.</p><form id=f><label>اسم المستخدم</label><input name=username required><label>كلمة المرور</label><input name=password type=password required><div class=error id=e></div><button>دخول</button></form><small>الخادم يستمع على هذا الحاسوب فقط.</small><script>f.onsubmit=async e=>{e.preventDefault();let r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.fromEntries(new FormData(f)))}),j=await r.json();if(r.ok)location.reload();else document.querySelector('#e').textContent=j.error}</script>""")," text/html; charset=utf-8".strip());return
            f=ROOT/"index.html"
            if f.is_file(): self.send_data(200,f.read_bytes(),"text/html; charset=utf-8")
            else:self.reply(404,{"error":"ملف الواجهة غير موجود"})
            return
        if path.startswith("/api/"):
            if not self.authorized():return
            if path=="/api/auth/me":self.reply(200,{"authenticated":True,"csrfToken":self.current()[1]});return
            if path=="/api/school-structure":
                self.reply(200,self.school_structure());return
            if path in ("/api/subjects","/api/lessons"):
                table=path.rsplit("/",1)[1]
                with dbopen() as c: rows=c.execute(f"SELECT * FROM {table} ORDER BY updated_at DESC").fetchall()
                self.reply(200,{"items":[dict(r) for r in rows]});return
            if path=="/api/records":
                kind=self.get_query("kind")
                if kind not in ("students","exams","attendance","notes","support","ideas","videos"):
                    self.reply(400,{"error":"نوع السجل غير صالح"});return
                with dbopen() as c: rows=c.execute("SELECT * FROM records WHERE kind=? ORDER BY updated_at DESC",(kind,)).fetchall()
                self.reply(200,{"items":[{"id":r["id"],"kind":r["kind"],"title":r["title"],"details":r["details"],"data":json.loads(r["data_json"]),"created_at":r["created_at"],"updated_at":r["updated_at"]} for r in rows]});return
            if path=="/api/students":
                with dbopen() as c:
                    rows=c.execute("SELECT r.id,r.title,r.details,r.created_at,r.updated_at,p.profile_json FROM records r LEFT JOIN student_profiles p ON p.student_id=r.id WHERE r.kind='students' ORDER BY r.title COLLATE NOCASE").fetchall()
                self.reply(200,{"items":[{"id":r["id"],"name":r["title"],"details":r["details"],"createdAt":r["created_at"],"updatedAt":r["updated_at"],"profile":json.loads(r["profile_json"] or "{}")} for r in rows]});return
            if path.startswith("/api/students/") and path.endswith("/events"):
                student_id=path.split("/")[3]
                with dbopen() as c:
                    if not c.execute("SELECT 1 FROM records WHERE id=? AND kind='students'",(student_id,)).fetchone(): self.reply(404,{"error":"الطالب غير موجود"});return
                    rows=c.execute("SELECT * FROM student_events WHERE student_id=? ORDER BY event_date DESC,created_at DESC",(student_id,)).fetchall()
                self.reply(200,{"items":[{"id":r["id"],"type":r["event_type"],"title":r["title"],"date":r["event_date"],"details":r["details"],"data":json.loads(r["event_json"]),"createdAt":r["created_at"],"updatedAt":r["updated_at"]} for r in rows]});return
            self.reply(404,{"error":"المسار غير موجود"});return
        rel=unquote(path.lstrip("/")); f=(ROOT/rel).resolve()
        if not str(f).startswith(str(ROOT.resolve())+os.sep) or not f.is_file():self.send_error(404);return
        self.send_data(200,f.read_bytes(),mimetypes.guess_type(f.name)[0] or "application/octet-stream")
    def do_POST(self):
        path=urlparse(self.path).path
        # Cover uploads are sent as raw JPEG bytes, not JSON/base64.
        # This avoids JSON body-size limits and unnecessary 33% base64 expansion.
        if path=="/api/covers":
            if not self.authorized():return
            try:n=int(self.headers.get("Content-Length","0"))
            except ValueError:self.reply(400,{"error":"حجم صورة الغلاف غير صالح"});return
            if n<1 or n>2*1024*1024:self.reply(413,{"error":"حجم صورة الغلاف يجب ألا يتجاوز 2MB"});return
            if self.headers.get("Content-Type","").split(";",1)[0].strip().lower()!="image/jpeg":
                self.reply(415,{"error":"صيغة الغلاف يجب أن تكون JPEG"});return
            payload=self.rfile.read(n)
            if len(payload)!=n:self.reply(400,{"error":"لم تصل بيانات الصورة كاملة"});return
            if not payload.startswith(bytes.fromhex("ffd8ff")):
                self.reply(400,{"error":"الملف المرسل ليس صورة JPEG صالحة"});return
            name=secrets.token_hex(16)+".jpg"
            try:(FILES/name).write_bytes(payload)
            except OSError:self.reply(500,{"error":"تعذر حفظ صورة الغلاف محلياً"});return
            self.reply(200,{"ok":True,"url":"/covers/"+name});return
        try:data=self.body()
        except (ValueError,UnicodeDecodeError,json.JSONDecodeError) as e:self.reply(400,{"error":str(e)});return
        if path=="/api/auth/logout":
            x=self.current()
            if x:
                with lock:sessions.pop(x[0],None)
            self.reply(200,{"ok":True},{"Set-Cookie":"education_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"});return
        if path=="/api/auth/setup":
            u,p=str(data.get("username","")).strip(),str(data.get("password",""))
            if has_admin():self.reply(409,{"error":"تم إعداد حساب المسؤول مسبقاً"});return
            if not 3<=len(u)<=40 or len(p)<12:self.reply(400,{"error":"اسم المستخدم 3 أحرف على الأقل وكلمة المرور 12 حرفاً على الأقل"});return
            salt=secrets.token_bytes(32)
            try:
                with dbopen() as c:c.execute("INSERT INTO admin(id,username,password_hash,password_salt) VALUES(1,?,?,?)",(u,digest(p,salt),salt.hex()))
            except sqlite3.IntegrityError:self.reply(409,{"error":"تعذر إعداد حساب المسؤول"});return
            self.new_session();return
        if path=="/api/auth/login":
            u,p=str(data.get("username","")).strip(),str(data.get("password",""))
            with dbopen() as c:a=c.execute("SELECT * FROM admin WHERE id=1 AND username=?",(u,)).fetchone()
            if not a or not hmac.compare_digest(digest(p,bytes.fromhex(a["password_salt"])),a["password_hash"]):
                time.sleep(.35);self.reply(401,{"error":"اسم المستخدم أو كلمة المرور غير صحيحة"});return
            self.new_session();return
        if not self.authorized():return
        if path=="/api/school-structure":self.update_school_structure(data);return
        if path in ("/api/subjects","/api/lessons"):self.save(path.rsplit("/",1)[1],data);return
        if path=="/api/students":
            import re
            sid=str(data.get("id","")); name=str(data.get("name","")).strip(); details=str(data.get("details",""))[:20000]; profile=data.get("profile",{})
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",sid) or not name or len(name)>180 or not isinstance(profile,dict):
                self.reply(400,{"error":"بيانات ملف الطالب غير صالحة"});return
            now=time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()); grade_id=str(profile.get("gradeId","")).strip(); section_id=str(profile.get("sectionId","")).strip()
            try:
                with dbopen() as c:
                    if grade_id and not c.execute("SELECT 1 FROM school_levels WHERE id=?",(grade_id,)).fetchone(): raise ValueError("المستوى الدراسي غير موجود")
                    if section_id and (not grade_id or not c.execute("SELECT 1 FROM school_sections WHERE id=? AND level_id=?",(section_id,grade_id)).fetchone()): raise ValueError("القسم لا ينتمي إلى المستوى المحدد")
                    c.execute("INSERT INTO records(id,kind,title,details,data_json,created_at,updated_at) VALUES(?,'students',?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET kind='students',title=excluded.title,details=excluded.details,data_json=excluded.data_json,updated_at=excluded.updated_at",(sid,name,details,json.dumps(profile,ensure_ascii=False),str(data.get("createdAt",now)),now))
                    c.execute("INSERT INTO student_profiles(student_id,profile_json,updated_at) VALUES(?,?,?) ON CONFLICT(student_id) DO UPDATE SET profile_json=excluded.profile_json,updated_at=excluded.updated_at",(sid,json.dumps(profile,ensure_ascii=False),now))
            except (ValueError,sqlite3.IntegrityError) as e:
                self.reply(400,{"error":str(e) or "تعذر حفظ ملف الطالب"});return
            self.reply(200,{"ok":True,"id":sid});return
        if path.startswith("/api/students/") and path.endswith("/events"):
            import re
            parts=path.strip("/").split("/"); student_id=parts[2]; event_id=str(data.get("id","")); event_type=str(data.get("type","")); title=str(data.get("title","")).strip(); event_date=str(data.get("date","")).strip(); details=str(data.get("details",""))[:20000]; event_data=data.get("data",{})
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",event_id) or event_type not in ("attendance","exam","note","support","skill","behavior","communication") or not title or len(title)>180 or not event_date or not isinstance(event_data,dict):
                self.reply(400,{"error":"بيانات المتابعة غير صالحة"});return
            if event_type=="attendance" and event_data.get("status") not in ("حاضر","غائب","متأخر","غياب مبرر"): self.reply(400,{"error":"حدد حالة حضور صحيحة"});return
            if event_type=="exam":
                try: score=float(event_data.get("score")); maximum=float(event_data.get("maxScore"))
                except (TypeError,ValueError): self.reply(400,{"error":"أدخل علامة الامتحان والدرجة القصوى"});return
                if maximum<=0 or score<0 or score>maximum: self.reply(400,{"error":"العلامة يجب أن تكون بين صفر والدرجة القصوى"});return
            if event_type=="skill":
                try: rating=int(event_data.get("rating"))
                except (TypeError,ValueError): self.reply(400,{"error":"اختر تقييماً للمهارة من 1 إلى 5"});return
                if rating<1 or rating>5: self.reply(400,{"error":"تقييم المهارة يجب أن يكون من 1 إلى 5"});return
            now=time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())
            with dbopen() as c:
                if not c.execute("SELECT 1 FROM records WHERE id=? AND kind='students'",(student_id,)).fetchone(): self.reply(404,{"error":"الطالب غير موجود"});return
                c.execute("INSERT INTO student_events(id,student_id,event_type,title,event_date,details,event_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",(event_id,student_id,event_type,title,event_date,details,json.dumps(event_data,ensure_ascii=False),now,now))
            self.reply(200,{"ok":True,"id":event_id});return
        if path=="/api/records":
            import re
            kind=str(data.get("kind","")); rid=str(data.get("id","")); title=str(data.get("title","")).strip(); details=str(data.get("details",""))
            if kind not in ("students","exams","attendance","notes","support","ideas","videos") or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",rid) or not title or len(title)>180 or len(details)>20000:
                self.reply(400,{"error":"بيانات السجل غير صالحة"});return
            now=time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())
            record_data=data.get("data",{})
            if not isinstance(record_data,dict): self.reply(400,{"error":"بيانات تصنيف السجل غير صالحة"});return
            grade_id=str(record_data.get("gradeId","")).strip(); section_id=str(record_data.get("sectionId","")).strip(); student_id=str(record_data.get("studentId","")).strip()
            if kind=="attendance" and (not student_id or record_data.get("status") not in ("حاضر","غائب","متأخر","غياب مبرر")): self.reply(400,{"error":"اختر الطالب وحالة الحضور"});return
            if kind=="exams" and student_id and (record_data.get("score") in (None,"") or record_data.get("max_score") in (None,"")): self.reply(400,{"error":"أدخل علامة الطالب والدرجة القصوى لربط النتيجة بملفه"});return
            with dbopen() as c:
                if student_id and not c.execute("SELECT 1 FROM records WHERE id=? AND kind='students'",(student_id,)).fetchone(): self.reply(400,{"error":"الطالب المرتبط غير موجود"});return
                if grade_id and not c.execute("SELECT 1 FROM school_levels WHERE id=?",(grade_id,)).fetchone(): self.reply(400,{"error":"المستوى الدراسي غير موجود"});return
                if section_id and (not grade_id or not c.execute("SELECT 1 FROM school_sections WHERE id=? AND level_id=?",(section_id,grade_id)).fetchone()): self.reply(400,{"error":"القسم لا ينتمي إلى المستوى المحدد"});return
                c.execute("INSERT INTO records VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,title=excluded.title,details=excluded.details,data_json=excluded.data_json,updated_at=excluded.updated_at",(rid,kind,title,details,json.dumps(record_data,ensure_ascii=False),str(data.get("created_at",now)),now))
                if kind=="students":
                    c.execute("INSERT INTO student_profiles(student_id,profile_json,updated_at) VALUES(?,?,?) ON CONFLICT(student_id) DO UPDATE SET profile_json=excluded.profile_json,updated_at=excluded.updated_at",(rid,json.dumps(record_data,ensure_ascii=False),now))
                if kind in ("attendance","notes","exams"):
                    linked_student=student_id
                    if not linked_student:
                        legacy_name=str(record_data.get("student","")).strip()
                        matches=c.execute("SELECT id FROM records WHERE kind='students' AND lower(title)=lower(?)",(legacy_name,)).fetchall() if legacy_name else []
                        linked_student=matches[0]["id"] if len(matches)==1 else ""
                    c.execute("DELETE FROM student_events WHERE id=?",("legacy-"+rid,))
                    event_type={"attendance":"attendance","notes":"note","exams":"exam"}.get(kind)
                    if linked_student and event_type and (kind!="exams" or (record_data.get("score") not in (None,"") and record_data.get("max_score") not in (None,""))):
                        event_data=dict(record_data)
                        if "max_score" in event_data: event_data["maxScore"]=event_data.get("max_score")
                        event_date=str(event_data.get("date") or data.get("created_at",now))[:10]
                        c.execute("INSERT INTO student_events(id,student_id,event_type,title,event_date,details,event_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",("legacy-"+rid,linked_student,event_type,title,event_date,details,json.dumps(event_data,ensure_ascii=False),str(data.get("created_at",now)),now))
            self.reply(200,{"ok":True,"id":rid});return
        self.reply(404,{"error":"المسار غير موجود"})
    def school_structure(self):
        with dbopen() as c:
            levels=c.execute("SELECT id,label,sort_order,active FROM school_levels ORDER BY sort_order").fetchall()
            sections=c.execute("SELECT id,level_id,label,sort_order,active FROM school_sections ORDER BY level_id,sort_order").fetchall()
            hidden=c.execute("SELECT section_id,subject_id FROM hidden_section_subjects ORDER BY section_id,subject_id").fetchall()
        return {"levels":[dict(x) for x in levels],"sections":[dict(x) for x in sections],"hiddenSubjects":[{"sectionId":x["section_id"],"subjectId":x["subject_id"]} for x in hidden]}

    def update_school_structure(self,d):
        import re
        action=str(d.get("action",""))
        try:
            with dbopen() as c:
                if action=="set_section_active":
                    sid=str(d.get("sectionId",""))
                    if not c.execute("SELECT 1 FROM school_sections WHERE id=?",(sid,)).fetchone(): raise ValueError("القسم غير موجود")
                    c.execute("UPDATE school_sections SET active=? WHERE id=?",(1 if d.get("active") else 0,sid))
                elif action=="add_section":
                    level_id=str(d.get("levelId","")); label=str(d.get("label","")).strip()
                    if not c.execute("SELECT 1 FROM school_levels WHERE id=? AND active=1",(level_id,)).fetchone(): raise ValueError("اختر مستوى دراسياً فعالاً")
                    if not 1<=len(label)<=30: raise ValueError("اسم القسم مطلوب وبحد أقصى 30 حرفاً")
                    if c.execute("SELECT 1 FROM school_sections WHERE level_id=? AND label=?",(level_id,label)).fetchone(): raise ValueError("هذا القسم موجود في المستوى")
                    order=c.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM school_sections WHERE level_id=?",(level_id,)).fetchone()[0]
                    sid=str(d.get("id",""))
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",sid): raise ValueError("معرّف القسم غير صالح")
                    c.execute("INSERT INTO school_sections(id,level_id,label,sort_order,active) VALUES(?,?,?,?,1)",(sid,level_id,label,order))
                elif action=="set_subject_visibility":
                    sid=str(d.get("sectionId","")); subject_id=str(d.get("subjectId",""))
                    if not c.execute("SELECT 1 FROM school_sections WHERE id=?",(sid,)).fetchone(): raise ValueError("القسم غير موجود")
                    if not c.execute("SELECT 1 FROM subjects WHERE id=?",(subject_id,)).fetchone(): raise ValueError("المادة غير موجودة")
                    if bool(d.get("visible",True)):
                        c.execute("DELETE FROM hidden_section_subjects WHERE section_id=? AND subject_id=?",(sid,subject_id))
                    else:
                        c.execute("INSERT OR IGNORE INTO hidden_section_subjects(section_id,subject_id,created_at) VALUES(?,?,?)",(sid,subject_id,time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())))
                elif action=="delete_section":
                    sid=str(d.get("sectionId",""))
                    row=c.execute("SELECT * FROM school_sections WHERE id=?",(sid,)).fetchone()
                    if not row: raise ValueError("القسم غير موجود")
                    if re.fullmatch(r"grade-[1-6]-[1-5]",sid): raise ValueError("الأقسام الافتراضية لا تُحذف نهائياً؛ عطّل القسم للاحتفاظ بإمكانية إعادته.")
                    used_lesson=c.execute("SELECT 1 FROM lessons WHERE grade_id=? AND section_id=? LIMIT 1",(row["level_id"],sid)).fetchone()
                    used_record=c.execute("SELECT 1 FROM records WHERE data_json LIKE ? LIMIT 1",("%"+sid+"%",)).fetchone()
                    if used_lesson or used_record: raise ValueError("هذا القسم مرتبط ببيانات محفوظة. عطّله بدلاً من حذفه حتى لا تفقد تصنيف السجلات.")
                    c.execute("DELETE FROM school_sections WHERE id=?",(sid,))
                else: raise ValueError("عملية إدارة الأقسام غير معروفة")
        except (ValueError,sqlite3.IntegrityError) as e:
            self.reply(400,{"error":str(e) or "تعذر تحديث الهيكل الدراسي"});return
        self.reply(200,{"ok":True,**self.school_structure()})

    def save(self,table,d):
        import re
        rid=str(d.get("id",""))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",rid):self.reply(400,{"error":"معرّف السجل غير صالح"});return
        now=time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())
        try:
            grade_id=None; section_id=None
            if table=="subjects":
                name=str(d.get("name","")).strip()
                if not name or len(name)>100:raise ValueError("اسم المادة مطلوب وبحد أقصى 100 حرف")
                v=(rid,name,str(d.get("description",""))[:500],str(d.get("icon","▤"))[:4],str(d.get("color","#eef1ff"))[:20],str(d.get("createdAt",now)),now,str(d.get("coverUrl",""))[:200])
                sql="INSERT INTO subjects(id,name,description,icon,color,created_at,updated_at,cover_url) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,description=excluded.description,icon=excluded.icon,color=excluded.color,updated_at=excluded.updated_at,cover_url=excluded.cover_url"
            else:
                title,body,sid=str(d.get("title","")).strip(),str(d.get("body","")),str(d.get("subjectId",""));status=str(d.get("status","draft"))
                if not title or len(title)>160 or not body or len(body)>800000 or status not in ("draft","published","archived"):raise ValueError("بيانات الدرس غير مكتملة أو غير صالحة")
                grade_id=str(d.get("gradeId","")).strip() or None; section_id=str(d.get("sectionId","")).strip() or None
                v=(rid,sid,title,str(d.get("summary",""))[:500],body,status,str(d.get("createdAt",now)),now,grade_id,section_id,str(d.get("coverUrl",""))[:200])
                sql="INSERT INTO lessons(id,subject_id,title,summary,body,status,created_at,updated_at,grade_id,section_id,cover_url) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET subject_id=excluded.subject_id,title=excluded.title,summary=excluded.summary,body=excluded.body,status=excluded.status,updated_at=excluded.updated_at,grade_id=excluded.grade_id,section_id=excluded.section_id,cover_url=excluded.cover_url"
            with dbopen() as c:
                if grade_id and not c.execute("SELECT 1 FROM school_levels WHERE id=?",(grade_id,)).fetchone(): raise ValueError("المستوى الدراسي غير موجود")
                if section_id and (not grade_id or not c.execute("SELECT 1 FROM school_sections WHERE id=? AND level_id=?",(section_id,grade_id)).fetchone()): raise ValueError("القسم لا ينتمي إلى المستوى المحدد")
                c.execute(sql,v)
            self.reply(200,{"ok":True,"id":rid})
        except (ValueError,sqlite3.IntegrityError) as e:self.reply(400,{"error":str(e) or "تعذر حفظ السجل"})
    def do_DELETE(self):
        if not self.authorized():return
        p=urlparse(self.path).path.strip("/").split("/")
        if len(p)==5 and p[0]=="api" and p[1]=="students" and p[3]=="events":
            with dbopen() as c:c.execute("DELETE FROM student_events WHERE id=? AND student_id=?",(p[4],p[2]))
            self.reply(200,{"ok":True});return
        if len(p)==3 and p[0]=="api" and p[1]=="records":
            with dbopen() as c:c.execute("DELETE FROM records WHERE id=?",(p[2],))
            self.reply(200,{"ok":True});return
        if len(p)!=3 or p[0]!="api" or p[1] not in ("subjects","lessons"):self.reply(404,{"error":"المسار غير موجود"});return
        try:
            with dbopen() as c:c.execute(f"DELETE FROM {p[1]} WHERE id=?",(p[2],))
            self.reply(200,{"ok":True})
        except sqlite3.IntegrityError:self.reply(409,{"error":"لا يمكن حذف مادة مرتبطة بدروس"})

def main():
    initialize(); server=ThreadingHTTPServer((HOST,PORT),Handler);server.daemon_threads=True
    print(f"Education يعمل محلياً على http://{HOST}:{PORT}");print(f"قاعدة البيانات: {DB}")
    print("أوقف الخادم عبر Ctrl+C. لا تغلق النافذة أثناء الحفظ.")
    try:server.serve_forever(poll_interval=.5)
    except KeyboardInterrupt:print("\nجارٍ إيقاف Education...")
    finally:server.server_close()

if __name__=="__main__":main()
