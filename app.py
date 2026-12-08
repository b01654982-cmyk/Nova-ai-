import os
import json
import sqlite3
import base64
import uuid
from pathlib import Path
from datetime import datetime, timezone

from flask import (
    Flask, render_template, request, jsonify,
    Response, stream_with_context
)
from dotenv import load_dotenv
from google import genai
from google.genai import types

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "nova.db"

load_dotenv(BASE_DIR / ".env")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024

API_KEY = os.getenv("GEMINI_API_KEY")
DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

AVAILABLE_MODELS = [
    model.strip()
    for model in os.getenv("GEMINI_MODELS", DEFAULT_MODEL).split(",")
    if model.strip()
]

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


init_db()


# ---------------- MAIN PAGE ----------------

@app.route("/")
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
def list_chats():
    with get_db() as db:
        rows = db.execute(
            """SELECT id, title, model, created_at, updated_at
            FROM chats ORDER BY updated_at DESC"""
        ).fetchall()

    return jsonify({"chats": [dict(row) for row in rows]})


@app.route("/api/chats", methods=["POST"])
def new_chat():
    data = request.get_json(silent=True) or {}
    model = data.get("model", DEFAULT_MODEL)

    if model not in AVAILABLE_MODELS:
        model = DEFAULT_MODEL

    chat_id = create_chat(model=model)

    return jsonify({
        "id": chat_id,
        "title": "New chat",
        "model": model
    })


@app.route("/api/chats/<chat_id>", methods=["GET"])
def read_chat(chat_id):
    with get_db() as db:
        chat = db.execute(
            "SELECT * FROM chats WHERE id = ?",
            (chat_id,)
        ).fetchone()

    if not chat:
        return jsonify({"error": "Chat not found"}), 404

    return jsonify({
        "chat": dict(chat),
        "messages": get_chat_messages(chat_id)
    })


@app.route("/api/chats/<chat_id>", methods=["PATCH"])
def update_chat(chat_id):
    data = request.get_json(silent=True) or {}
    title = data.get("title")

    if not isinstance(title, str) or not title.strip():
        return jsonify({"error": "Invalid title"}), 400

    with get_db() as db:
        result = db.execute(
            "UPDATE chats SET title = ?, updated_at = ? WHERE id = ?",
            (title.strip()[:100], now(), chat_id)
        )

    if result.rowcount == 0:
        return jsonify({"error": "Chat not found"}), 404

    return jsonify({"success": True})


@app.route("/api/chats/<chat_id>", methods=["DELETE"])
def delete_chat(chat_id):
    with get_db() as db:
        db.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
        result = db.execute("DELETE FROM chats WHERE id = ?", (chat_id,))

    if result.rowcount == 0:
        return jsonify({"error": "Chat not found"}), 404

    return jsonify({"success": True})


# ---------------- STREAMING CHAT ----------------

@app.route("/api/chat/stream", methods=["POST"])
def stream_chat():
    if not client:
        return jsonify({"error": "Gemini API key is not configured."}), 503

    data = request.get_json(silent=True) or {}

    message = data.get("message", "").strip()
    chat_id = data.get("chat_id")
    model = data.get("model", DEFAULT_MODEL)
    images = data.get("images", [])

    if not message and not images:
        return jsonify({"error": "Message is empty."}), 400

    if model not in AVAILABLE_MODELS:
        return jsonify({"error": "Selected model is not allowed."}), 400

    if not isinstance(images, list) or len(images) > 4:
        return jsonify({"error": "Maximum 4 images are allowed."}), 400

    if chat_id:
        with get_db() as db:
            chat = db.execute(
                "SELECT id FROM chats WHERE id = ?",
                (chat_id,)
            ).fetchone()

        if not chat:
            return jsonify({"error": "Chat not found."}), 404
    else:
        chat_id = create_chat(
            title=(message[:45] if message else "Image analysis"),
            model=model
        )

    history = get_chat_messages(chat_id)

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
    save_message(chat_id, "user", user_text)

    def generate():
        assistant_text = ""

        yield "event: meta\ndata: " + json.dumps({
            "chat_id": chat_id,
            "model": model
        }) + "\n\n"

        try:
            stream = client.models.generate_content_stream(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    temperature=0.7,
                    max_output_tokens=4096
                )
            )

            for chunk in stream:
                chunk_text = chunk.text or ""

                if chunk_text:
                    assistant_text += chunk_text

                    yield "event: token\ndata: " + json.dumps({
                        "text": chunk_text
                    }, ensure_ascii=False) + "\n\n"

            if assistant_text:
                save_message(chat_id, "model", assistant_text)

                yield "event: done\ndata: " + json.dumps({
                    "chat_id": chat_id
                }) + "\n\n"
            else:
                yield "event: error\ndata: " + json.dumps({
                    "error": "Gemini returned an empty response."
                }) + "\n\n"

        except Exception:
            app.logger.exception("Gemini streaming request failed")

            yield "event: error\ndata: " + json.dumps({
                "error": "Nova AI could not generate a response. Check your model, API key and connection."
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
    return jsonify({
        "status": "online",
        "name": "Nova AI",
        "gemini": bool(client),
        "database": DB_PATH.exists()
    })


if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        threaded=True
    )
