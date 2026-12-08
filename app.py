import os
import json
import sqlite3
import base64
import uuid
import urllib.request
from pathlib import Path
from sqlalchemy import text
from datetime import datetime, timezone

from flask import (
    Flask, render_template, request, jsonify,
    Response, stream_with_context
)
from dotenv import load_dotenv
from google import genai
from google.genai import types

from flask_migrate import Migrate
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from config import Config
from models import db, User, Chat, Message
from forms import RegisterForm, LoginForm
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash, check_password_hash
from flask import redirect, url_for, flash

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "nova.db"

load_dotenv(BASE_DIR / ".env")

app = Flask(__name__)
app.config.from_object(Config)

csrf = CSRFProtect(app)

db.init_app(app)
migrate = Migrate(app, db)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024

API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_DEFAULT_MODEL = os.getenv(
    "GEMINI_MODEL", "gemini-3.5-flash-lite"
)

GEMINI_MODELS = [
    model.strip()
    for model in os.getenv(
        "GEMINI_MODELS", GEMINI_DEFAULT_MODEL
    ).split(",")
    if model.strip()
]

OLLAMA_BASE_URL = os.getenv(
    "OLLAMA_BASE_URL", "http://127.0.0.1:11434"
).rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:3b")
OLLAMA_ENABLED = os.getenv("OLLAMA_ENABLED", "true").lower() in (
    "1", "true", "yes", "on"
)

if OLLAMA_ENABLED:
    DEFAULT_MODEL = "ollama:" + OLLAMA_MODEL
    AVAILABLE_MODELS = [DEFAULT_MODEL, *GEMINI_MODELS]
else:
    DEFAULT_MODEL = GEMINI_DEFAULT_MODEL
    AVAILABLE_MODELS = GEMINI_MODELS

client = genai.Client(api_key=API_KEY) if API_KEY else None

SYSTEM_PROMPT = """
You are Nova AI, an intelligent, helpful and friendly AI assistant.

Your rules:
- Adapt to the user's language.
- Give accurate and useful answers.
- Explain difficult topics step by step.
- Use Markdown formatting when useful.
- Format programming code in fenced code blocks.
- Be honest when you do not know something.
- Do not invent facts or sources.
"""

# ---------------- DATABASE ----------------

def get_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                model TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(chat_id) REFERENCES chats(id)
            )
        """)


def now():
    return datetime.now(timezone.utc).isoformat()


def create_chat(title="New chat", model=DEFAULT_MODEL):
    chat_id = str(uuid.uuid4())
    timestamp = now()

    with get_db() as db:
        db.execute(
            """INSERT INTO chats
            (id, title, model, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)""",
            (chat_id, title, model, timestamp, timestamp)
        )

    return chat_id


def save_message(chat_id, role, content):
    with get_db() as db:
        db.execute(
            """INSERT INTO messages
            (chat_id, role, content, created_at)
            VALUES (?, ?, ?, ?)""",
            (chat_id, role, content, now())
        )

        db.execute(
            "UPDATE chats SET updated_at = ? WHERE id = ?",
            (now(), chat_id)
        )


def get_chat_messages(chat_id):
    with get_db() as db:
        rows = db.execute(
            """SELECT role, content, created_at
            FROM messages WHERE chat_id = ?
            ORDER BY id""",
            (chat_id,)
        ).fetchall()

    return [dict(row) for row in rows]


# ---------------- POSTGRESQL CHAT FUNCTIONS ----------------

def create_user_chat(user_id, title="New chat", model=DEFAULT_MODEL):
    chat = Chat(
        id=str(uuid.uuid4()),
        user_id=user_id,
        title=title[:100],
        model=model
    )
    db.session.add(chat)
    db.session.commit()
    return chat


def get_user_chat(user_id, chat_id):
    return Chat.query.filter_by(
        id=chat_id,
        user_id=user_id
    ).first()


def save_user_message(chat, role, content):
    message = Message(
        chat_id=chat.id,
        role=role,
        content=content
    )
    db.session.add(message)
    chat.updated_at = datetime.now(timezone.utc)
    db.session.commit()


def get_user_chat_messages(chat):
    return [
        {
            "role": message.role,
            "content": message.content,
            "created_at": message.created_at.isoformat()
        }
        for message in chat.messages
    ]


init_db()




# ---------------- AUTHENTICATION ----------------

@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("home"))

    form = RegisterForm()

    if form.validate_on_submit():
        username = form.username.data.strip()
        email = form.email.data.strip().lower()

        existing = User.query.filter(
            db.or_(
                db.func.lower(User.username) == username.lower(),
                db.func.lower(User.email) == email
            )
        ).first()

        if existing:
            flash("Username or email is already registered.", "error")
        else:
            user = User(
                username=username,
                email=email,
                password_hash=generate_password_hash(form.password.data)
            )

            db.session.add(user)
            db.session.commit()

            login_user(user)
            flash("Your account has been created successfully.", "success")
            return redirect(url_for("home"))

    return render_template("register.html", form=form)


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("home"))

    form = LoginForm()

    if form.validate_on_submit():
        identity = form.username.data.strip()

        user = User.query.filter(
            db.or_(
                db.func.lower(User.username) == identity.lower(),
                db.func.lower(User.email) == identity.lower()
            )
        ).first()

        if user and check_password_hash(
            user.password_hash,
            form.password.data
        ):
            login_user(user, fresh=True)
            return redirect(url_for("home"))

        flash("Invalid username/email or password.", "error")

    return render_template("login.html", form=form)


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


# ---------------- MAIN PAGE ----------------

@app.route("/")
@login_required
def home():
    return render_template("index.html")


# ---------------- MODELS ----------------

@app.route("/api/models")
def models():
    return jsonify({
        "models": AVAILABLE_MODELS,
        "default": DEFAULT_MODEL
    })


# ---------------- CHATS ----------------

@app.route("/api/chats", methods=["GET"])
@login_required
def list_chats():
    chats = (
        Chat.query
        .filter_by(user_id=current_user.id)
        .order_by(Chat.updated_at.desc())
        .all()
    )

    return jsonify({
        "chats": [
            {
                "id": chat.id,
                "title": chat.title,
                "model": chat.model,
                "created_at": chat.created_at.isoformat(),
                "updated_at": chat.updated_at.isoformat()
            }
            for chat in chats
        ]
    })


@app.route("/api/chats", methods=["POST"])
@login_required
def new_chat():
    data = request.get_json(silent=True) or {}
    model = data.get("model", DEFAULT_MODEL)

    if model not in AVAILABLE_MODELS:
        model = DEFAULT_MODEL

    chat = create_user_chat(
        user_id=current_user.id,
        model=model
    )

    return jsonify({
        "id": chat.id,
        "title": chat.title,
        "model": chat.model
    }), 201


@app.route("/api/chats/<chat_id>", methods=["GET"])
@login_required
def read_chat(chat_id):
    chat = get_user_chat(current_user.id, chat_id)

    if not chat:
        return jsonify({"error": "Chat not found"}), 404

    return jsonify({
        "chat": {
            "id": chat.id,
            "title": chat.title,
            "model": chat.model,
            "created_at": chat.created_at.isoformat(),
            "updated_at": chat.updated_at.isoformat()
        },
        "messages": get_user_chat_messages(chat)
    })


@app.route("/api/chats/<chat_id>", methods=["PATCH"])
@login_required
def update_chat(chat_id):
    data = request.get_json(silent=True) or {}
    title = data.get("title")

    if not isinstance(title, str) or not title.strip():
        return jsonify({"error": "Invalid title"}), 400

    chat = get_user_chat(current_user.id, chat_id)

    if not chat:
        return jsonify({"error": "Chat not found"}), 404

    chat.title = title.strip()[:100]
    chat.updated_at = datetime.now(timezone.utc)
    db.session.commit()

    return jsonify({"success": True})


@app.route("/api/chats/<chat_id>", methods=["DELETE"])
@login_required
def delete_chat(chat_id):
    chat = get_user_chat(current_user.id, chat_id)

    if not chat:
        return jsonify({"error": "Chat not found"}), 404

    db.session.delete(chat)
    db.session.commit()

    return jsonify({"success": True})


# ---------------- STREAMING CHAT ----------------

@app.route("/api/chat/stream", methods=["POST"])
@login_required
def stream_chat():
    data = request.get_json(silent=True) or {}

    message = data.get("message", "")
    chat_id = data.get("chat_id")
    model = data.get("model", DEFAULT_MODEL)
    images = data.get("images", [])
    web_search = data.get("web_search", False)

    if not isinstance(web_search, bool):
        return jsonify({"error": "Invalid web search setting."}), 400

    if not isinstance(message, str):
        return jsonify({"error": "Invalid message."}), 400

    message = message.strip()

    if not message and not images:
        return jsonify({"error": "Message is empty."}), 400

    if model not in AVAILABLE_MODELS:
        return jsonify({"error": "Selected model is not allowed."}), 400

    if not isinstance(images, list) or len(images) > 4:
        return jsonify({"error": "Maximum 4 images are allowed."}), 400

    is_ollama = model.startswith("ollama:")

    if is_ollama and images:
        return jsonify({
            "error": "Qwen lokal modeli hozircha rasmlarni tahlil qilmaydi. Gemini modelini tanlang."
        }), 400

    if is_ollama and web_search:
        return jsonify({
            "error": "Search hozircha faqat Gemini modellarida ishlaydi."
        }), 400

    if not is_ollama and not client:
        return jsonify({
            "error": "Gemini API kaliti sozlanmagan. Lokal Qwen modelini tanlang."
        }), 503

    if chat_id:
        chat = get_user_chat(current_user.id, chat_id)

        if not chat:
            return jsonify({"error": "Chat not found."}), 404
    else:
        chat = create_user_chat(
            user_id=current_user.id,
            title=(message[:45] if message else "Image analysis"),
            model=model
        )

    history = get_user_chat_messages(chat)

    parts = []

    if message:
        parts.append(types.Part.from_text(text=message[:10000]))

    try:
        for image_data in images:
            if not isinstance(image_data, dict):
                continue

            data_url = image_data.get("data", "")

            if not isinstance(data_url, str) or "," not in data_url:
                continue

            header, encoded = data_url.split(",", 1)

            if not header.startswith("data:image/"):
                continue

            mime_type = header.split(";")[0].replace("data:", "")

            if mime_type not in (
                "image/jpeg", "image/png", "image/webp", "image/gif"
            ):
                continue

            binary = base64.b64decode(encoded, validate=True)

            if len(binary) > 5 * 1024 * 1024:
                return jsonify({"error": "Each image must be under 5 MB."}), 400

            parts.append(
                types.Part.from_bytes(
                    data=binary,
                    mime_type=mime_type
                )
            )

    except Exception:
        return jsonify({"error": "Invalid image data."}), 400

    if not parts:
        return jsonify({"error": "No valid message or image provided."}), 400

    contents = []

    for item in history[-20:]:
        if item["role"] not in ("user", "model"):
            continue

        contents.append({
            "role": item["role"],
            "parts": [{"text": item["content"][:10000]}]
        })

    contents.append({
        "role": "user",
        "parts": parts
    })

    user_text = message or "[Image attachment]"
    save_user_message(chat, "user", user_text)

    chat_id = chat.id
    user_id = current_user.id

    def generate():
        assistant_text = ""

        yield "event: meta\ndata: " + json.dumps({
            "chat_id": chat_id,
            "model": model
        }) + "\n\n"

        try:
            if is_ollama:
                ollama_messages = [
                    {"role": "system", "content": SYSTEM_PROMPT}
                ]

                for item in history[-20:]:
                    role = item["role"]
                    if role == "model":
                        role = "assistant"

                    if role in ("user", "assistant"):
                        ollama_messages.append({
                            "role": role,
                            "content": item["content"][:10000]
                        })

                if message:
                    ollama_messages.append({
                        "role": "user",
                        "content": message[:10000]
                    })

                payload = json.dumps({
                    "model": OLLAMA_MODEL,
                    "messages": ollama_messages,
                    "stream": True,
                    "options": {
                        "temperature": 0.7
                    }
                }).encode("utf-8")

                ollama_request = urllib.request.Request(
                    OLLAMA_BASE_URL + "/api/chat",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )

                with urllib.request.urlopen(
                    ollama_request, timeout=300
                ) as response:
                    for raw_line in response:
                        if not raw_line.strip():
                            continue

                        result = json.loads(raw_line.decode("utf-8"))

                        if result.get("error"):
                            raise RuntimeError("Ollama generation failed")

                        chunk_text = (
                            result.get("message", {}).get("content", "")
                        )

                        if chunk_text:
                            assistant_text += chunk_text
                            yield "event: token\ndata: " + json.dumps({
                                "text": chunk_text
                            }, ensure_ascii=False) + "\n\n"

                if assistant_text:
                    with app.app_context():
                        saved_chat = get_user_chat(user_id, chat_id)
                        if saved_chat:
                            save_user_message(
                                saved_chat, "model", assistant_text
                            )

                    yield "event: done\ndata: " + json.dumps({
                        "chat_id": chat_id,
                        "sources": []
                    }, ensure_ascii=False) + "\n\n"
                else:
                    yield "event: error\ndata: " + json.dumps({
                        "error": "Ollama javob qaytarmadi."
                    }, ensure_ascii=False) + "\n\n"

                return

            config_options = {
                "system_instruction": SYSTEM_PROMPT,
                "temperature": 0.7,
                "max_output_tokens": 4096
            }

            if web_search:
                config_options["tools"] = [
                    types.Tool(google_search=types.GoogleSearch())
                ]

            stream = client.models.generate_content_stream(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(**config_options)
            )

            sources = []
            seen_urls = set()

            for chunk in stream:
                for candidate in (getattr(chunk, "candidates", None) or []):
                    grounding = getattr(candidate, "grounding_metadata", None)

                    for item in (
                        getattr(grounding, "grounding_chunks", None) or []
                    ):
                        web_source = getattr(item, "web", None)
                        uri = getattr(web_source, "uri", None)
                        title = getattr(web_source, "title", None)

                        if (
                            isinstance(uri, str)
                            and uri.startswith(("https://", "http://"))
                            and uri not in seen_urls
                        ):
                            seen_urls.add(uri)
                            sources.append({
                                "title": title or uri,
                                "url": uri
                            })

                chunk_text = chunk.text or ""

                if chunk_text:
                    assistant_text += chunk_text

                    yield "event: token\ndata: " + json.dumps({
                        "text": chunk_text
                    }, ensure_ascii=False) + "\n\n"

            if assistant_text:
                with app.app_context():
                    saved_chat = get_user_chat(user_id, chat_id)
                    if saved_chat:
                        save_user_message(
                            saved_chat, "model", assistant_text
                        )

                yield "event: done\ndata: " + json.dumps({
                    "chat_id": chat_id,
                    "sources": sources
                }, ensure_ascii=False) + "\n\n"
            else:
                yield "event: error\ndata: " + json.dumps({
                    "error": "Gemini returned an empty response."
                }) + "\n\n"

        except Exception:
            app.logger.exception("AI streaming request failed")

            yield "event: error\ndata: " + json.dumps({
                "error": "Nova AI javob yarata olmadi. Model ishlayotganini tekshiring."
            }) + "\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no"
        }
    )


# ---------------- HEALTH ----------------

@app.route("/api/health")
def health():
    try:
        db.session.execute(text("SELECT 1"))
        database_status = True
    except Exception:
        db.session.rollback()
        database_status = False

    return jsonify({
        "status": "online" if database_status else "degraded",
        "name": "Nova AI",
        "gemini": bool(client),
        "database": database_status
    }), 200 if database_status else 503


if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        threaded=True
    )
