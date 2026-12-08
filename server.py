"""NovaAI lokal server. Ishga tushirish: python server.py"""
import json, os, getpass, urllib.request, urllib.error
import sqlite3, hashlib, hmac, secrets, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

MODEL = "gemini-3.8-flash"
PAGE = Path(__file__).with_name("NovaAI_index.html")
KEY = os.environ.get("GEMINI_API_KEY") or getpass.getpass("Gemini API kalitini kiriting (ekranda ko'rinmaydi): ").strip()
URL = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:streamGenerateContent?alt=sse"

DB = Path(__file__).with_name("nova.db")
FAILS = {}

def db(sql, *args):
    con = sqlite3.connect(DB)
    try:
        with con:
            return con.execute(sql, args).fetchone()
    finally:
        con.close()

db("CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY, salt BLOB, hash BLOB, chats TEXT DEFAULT '[]', about TEXT DEFAULT '')")
db("CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, name TEXT, expires REAL)")
digest = lambda text: hashlib.sha256(text.encode()).hexdigest()
pw_hash = lambda pw, salt: hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 600_000)

class Handler(BaseHTTPRequestHandler):
    def token(self):
        for item in self.headers.get("Cookie", "").split(";"):
            key, _, value = item.strip().partition("=")
            if key == "nova":
                return value
        return ""

    def user(self):
        row = db("SELECT name FROM sessions WHERE token=? AND expires>?", digest(self.token()), time.time())
        return row and row[0]

    def reply_json(self, obj, token=None):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if token is not None:
            age = 2592000 if token else 0
            self.send_header("Set-Cookie", f"nova={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={age}")
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode())

    def auth(self, data):
        name = str(data.get("name", "")).strip().lower()
        pw = str(data.get("password", ""))
        if self.path == "/api/register":
            if len(name) < 3 or len(pw) < 8:
                return self.error(400, "Login kamida 3, parol kamida 8 belgi bo'lsin")
            salt = os.urandom(16)
            try:
                db("INSERT INTO users(name,salt,hash) VALUES(?,?,?)", name, salt, pw_hash(pw, salt))
            except sqlite3.IntegrityError:
                return self.error(409, "Bu login band")
        else:
            recent = [t for t in FAILS.get(name, []) if time.time() - t < 300]
            if len(recent) >= 5:
                return self.error(429, "Ko'p urinish. 5 daqiqa kuting")
            row = db("SELECT salt,hash FROM users WHERE name=?", name)
            if not row or not hmac.compare_digest(pw_hash(pw, row[0]), row[1]):
                FAILS[name] = recent + [time.time()]
                return self.error(401, "Login yoki parol xato")
        token = secrets.token_urlsafe(32)
        db("INSERT INTO sessions VALUES(?,?,?)", digest(token), name, time.time() + 2592000)
        self.reply_json({"ok": True}, token)

    def send(self, code, kind, body=None):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def error(self, code, text):
        print("Xato:", text)
        self.send(code, "application/json", json.dumps({"error": text}).encode())

    def do_GET(self):
        if self.path == "/api/me":
            name = self.user()
            if not name:
                return self.send(401, "application/json", b"{}")
            chats, about = db("SELECT chats,about FROM users WHERE name=?", name)
            self.reply_json({"name": name, "chats": json.loads(chats), "about": about})
        elif self.path in ("/", "/NovaAI_index.html"):
            self.send(200, "text/html", PAGE.read_bytes())
        else:
            self.send(404, "text/plain")

    def do_POST(self):
        if "application/json" not in self.headers.get("Content-Type", ""):
            return self.send(404, "text/plain")
        size = int(self.headers.get("Content-Length", 0))
        if size > 15_000_000:
            return self.error(413, "Ma'lumot juda katta. Eski chatlarni o'chiring")
        data = json.loads(self.rfile.read(size))
        if self.path in ("/api/register", "/api/login"):
            return self.auth(data)
        name = self.user()
        if not name:
            return self.error(401, "Avval hisobingizga kiring")
        if self.path == "/api/logout":
            db("DELETE FROM sessions WHERE token=?", digest(self.token()))
            return self.reply_json({}, "")
        if self.path == "/api/chats":
            db("UPDATE users SET chats=? WHERE name=?", json.dumps(data["chats"]), name)
            return self.reply_json({})
        if self.path == "/api/about":
            db("UPDATE users SET about=? WHERE name=?", str(data["about"])[:2000], name)
            return self.reply_json({})
        if self.path != "/api/chat":
            return self.send(404, "text/plain")
        about = db("SELECT about FROM users WHERE name=?", name)[0]
        turns = data.get("history", []) + [{"role": "user", "content": data["message"], "image": data.get("image")}]
        def parts(t):
            image = t.get("image")
            extra = [{"inlineData": {"mimeType": "image/jpeg", "data": image}}] if image else []
            return extra + [{"text": t["content"]}]
        payload = {"contents": [{"role": t["role"], "parts": parts(t)} for t in turns],
                   "systemInstruction": {"parts": [{"text": "Your name is Nova AI. Reply in the user's language.\n" + about}]}}
        request = urllib.request.Request(URL, json.dumps(payload).encode(),
                                         {"Content-Type": "application/json", "x-goog-api-key": KEY})
        try:
            upstream = urllib.request.urlopen(request, timeout=120)
        except urllib.error.HTTPError as e:
            return self.error(e.code, e.read().decode(errors="replace")[:500])
        except OSError as e:
            return self.error(502, f"Gemini'ga ulanib bo'lmadi: {e}")
        self.send(200, "text/plain")
        with upstream:
            for line in upstream:
                if not line.startswith(b"data:"):
                    continue
                for c in json.loads(line[5:]).get("candidates", []):
                    for part in c.get("content", {}).get("parts", []):
                        if not part.get("thought"):
                            self.wfile.write(part.get("text", "").encode())
                self.wfile.flush()

print("Brauzerda oching: http://localhost:3000   (to'xtatish: Ctrl+C)")
ThreadingHTTPServer(("127.0.0.1", 3000), Handler).serve_forever()
