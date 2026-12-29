"""Private queue for a single owner and Instagram account. No Instagram actions."""

import io, json, os, re, secrets, sqlite3, time
from contextlib import contextmanager
import httpx
from fastapi import FastAPI, Depends, Header, HTTPException, UploadFile, Form, Response
from PIL import Image

KEY = os.environ["QUEUE_KEY"]
FIXED_OWNER = int(os.environ["OWNER_ID"])
PAIR_CODE = os.getenv("PAIR_CODE", "")
ACCOUNT = os.environ["IG_ACCOUNT"]
TOKEN = os.environ["BOT_TOKEN"]
DB = os.getenv("DB_PATH", "queue.db")
if (
    len(KEY) < 32
    or not KEY.isascii()
    or FIXED_OWNER < 0
    or (not FIXED_OWNER and not re.fullmatch(r"[A-Za-z0-9_-]{15,64}", PAIR_CODE))
    or not TOKEN
    or not re.fullmatch(r"[a-zA-Z0-9._]{1,30}", ACCOUNT)
):
    raise ValueError("Check settings")


@contextmanager
def tx():
    db = sqlite3.connect(DB, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


with tx() as db:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS binding(id INTEGER PRIMARY KEY CHECK(id=1), owner INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS posts(
      id INTEGER PRIMARY KEY, slug TEXT, rev INTEGER, account TEXT, caption TEXT,
      state TEXT, feedback TEXT DEFAULT '', result TEXT DEFAULT '', UNIQUE(slug,rev));
    CREATE TABLE IF NOT EXISTS slides(post INTEGER, pos INTEGER, data BLOB, PRIMARY KEY(post,pos));
    CREATE TABLE IF NOT EXISTS cursor_tg(id INTEGER PRIMARY KEY, offset INTEGER);
    INSERT OR IGNORE INTO cursor_tg VALUES(1,0);
    """)


def owner():
    if FIXED_OWNER:
        return FIXED_OWNER
    with tx() as db:
        row = db.execute("SELECT owner FROM binding WHERE id=1").fetchone()
        return row[0] if row else None


def authenticate(authorization: str = Header(default="")):
    if not secrets.compare_digest(authorization.encode(), ("Bearer " + KEY).encode()):
        raise HTTPException(401)


api = FastAPI(
    dependencies=[Depends(authenticate)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def telegram(method, files=None, **data):
    res = httpx.post(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=data,
        files=files,
        timeout=45,
    )
    if res.status_code != 200 or not res.json().get("ok"):
        raise RuntimeError("Telegram unavailable")
    return res.json()["result"]


def transition(db, pid, old, new, **extra):
    fields = "".join(", " + key + "=?" for key in extra)
    return db.execute(
        "UPDATE posts SET state=?" + fields + " WHERE id=? AND state=? AND account=?",
        [new, *extra.values(), pid, old, ACCOUNT],
    ).rowcount


@api.post("/posts")
def upload(
    slug: str = Form(),
    rev: int = Form(),
    caption: str = Form(),
    slides: list[UploadFile] = None,
):
    if (
        not re.fullmatch("[a-z0-9-]{1,50}", slug)
        or not caption.strip()
        or len(caption) > 2200
        or not 2 <= len(slides or []) <= 10
    ):
        raise HTTPException(422, "Check slug, caption and number of slides")
    recipient = owner()
    if not recipient:
        raise HTTPException(503, "Waiting for Telegram pairing")
    contents = []
    for i, f in enumerate(slides, 1):
        data = f.file.read(9_000_001)
        if f.filename != f"{i:02}.png" or len(data) > 9_000_000:
            raise HTTPException(422, "Check file names, order and size")
        try:
            with Image.open(io.BytesIO(data), formats=["PNG"]) as img:
                if img.size != (1080, 1350) or img.is_animated:
                    raise ValueError()
                img.load()
        except Exception:
            raise HTTPException(422, "Expected 1080x1350 PNG") from None
        contents.append(data)
    with tx() as db:
        last = db.execute(
            "SELECT * FROM posts WHERE slug=? ORDER BY rev DESC LIMIT 1", (slug,)
        ).fetchone()
        if rev != (last["rev"] + 1 if last else 1):
            raise HTTPException(409)
        if last:
            if last["account"] != ACCOUNT or last["state"] not in (
                "review",
                "changes",
                "approved",
                "failed",
            ):
                raise HTTPException(409)
            transition(db, last["id"], last["state"], "superseded")
        pid = db.execute(
            "INSERT INTO posts(slug,rev,account,caption,state) VALUES(?,?,?,?,'sending')",
            (slug, rev, ACCOUNT, caption),
        ).lastrowid
        db.executemany(
            "INSERT INTO slides VALUES(?,?,?)",
            [(pid, i, b) for i, b in enumerate(contents, 1)],
        )
    try:
        media = [
            dict(type="photo", media=f"attach://s{i}") for i in range(len(contents))
        ]
        files = {
            f"s{i}": (f"{i + 1:02}.png", b, "image/png") for i, b in enumerate(contents)
        }
        telegram(
            "sendMediaGroup", files=files, chat_id=recipient, media=json.dumps(media)
        )
        keys = [
            [dict(text=label, callback_data=f"{action}:{pid}")]
            for action, label in [
                ("ok", "Одобрить"),
                ("edit", "Доработать"),
                ("no", "Отклонить"),
            ]
        ]
        telegram(
            "sendMessage",
            chat_id=recipient,
            text=f"@{ACCOUNT} · {slug} · v{rev} · #{pid}\n\n{caption}",
            reply_markup=json.dumps(dict(inline_keyboard=keys)),
        )
    except Exception:
        with tx() as db:
            transition(db, pid, "sending", "failed")
        raise HTTPException(
            502, "Preview delivery uncertain. Review queue before resubmitting."
        ) from None
    with tx() as db:
        transition(db, pid, "sending", "review")
    return {"id": pid, "state": "review"}


@api.get("/posts")
def queue():
    with tx() as db:
        return [
            dict(row)
            for row in db.execute(
                """SELECT posts.*,
          (SELECT count(*) FROM slides WHERE post=posts.id) AS count FROM posts
          WHERE account=? ORDER BY id DESC""",
                (ACCOUNT,),
            )
        ]


@api.get("/posts/{pid}/slides/{pos}")
def download(pid: int, pos: int):
    with tx() as db:
        row = db.execute(
            "SELECT data FROM slides JOIN posts ON posts.id=slides.post WHERE post=? AND pos=? AND account=?",
            (pid, pos, ACCOUNT),
        ).fetchone()
        if not row:
            raise HTTPException(404)
        return Response(
            row[0], media_type="image/png", headers={"Cache-Control": "no-store"}
        )


@api.post("/posts/{pid}/claim")
def claim(pid: int):
    if os.getenv("ENABLE_CLAIM") != "1":
        raise HTTPException(403, "Disabled")
    with tx() as db:
        if not transition(db, pid, "approved", "publishing"):
            raise HTTPException(409)
    return {"id": pid, "state": "publishing"}


@api.post("/posts/{pid}/result")
def finish(pid: int, link: str = Form(default="")):
    if link and not re.fullmatch(
        r"https://(www\.)?instagram\.com/p/[A-Za-z0-9_-]+/?", link
    ):
        raise HTTPException(422)
    recipient = owner()
    state = "published" if link else "unknown"
    with tx() as db:
        if not transition(db, pid, "publishing", state, result=link):
            raise HTTPException(409)
    try:
        telegram(
            "sendMessage",
            chat_id=recipient,
            text=f"#{pid} " + (link or "Требуется проверка. Не повторять публикацию."),
        )
        notified = True
    except Exception:
        notified = False
    return dict(state=state, notified=notified)


def handle(update):
    cb = update.get("callback_query", {})
    msg = cb.get("message", {}) if cb else update.get("message", {})
    sender = (cb or msg).get("from", {}).get("id")
    chat = msg.get("chat", {})
    if not sender or sender != chat.get("id"):
        return
    recipient = owner()
    if not recipient:
        if (
            cb
            or chat.get("type") != "private"
            or not secrets.compare_digest(
                msg.get("text", "").strip().encode(), ("/start " + PAIR_CODE).encode()
            )
        ):
            return
        with tx() as db:
            if not db.execute(
                "INSERT OR IGNORE INTO binding VALUES(1,?)", (sender,)
            ).rowcount:
                return
        telegram(
            "sendMessage",
            chat_id=sender,
            text="Telegram подключён к Dot Carousel. Публикация требует одобрения каждой версии.",
        )
        return
    if sender != recipient:
        return
    if not cb and msg.get("text", "").split(" ", 1)[0] in ("/start", "/status"):
        enabled = os.getenv("ENABLE_CLAIM") == "1"
        telegram(
            "sendMessage",
            chat_id=sender,
            text="Dot Carousel подключён. Выдача постов "
            + ("включена." if enabled else "выключена."),
        )
        return
    if cb:
        match = re.fullmatch(r"(ok|edit|no):([0-9]{1,18})", cb.get("data", ""))
        if not match:
            return
        action, num = match.groups()
        state, text = {
            "ok": ("approved", "Одобрено"),
            "no": ("rejected", "Отклонено"),
            "edit": ("changes", f"Отправьте /edit {num} текст правок"),
        }[action]
        with tx() as db:
            if not transition(db, int(num), "review", state):
                text = "Кнопка уже неактивна"
        try:
            telegram("answerCallbackQuery", callback_query_id=cb["id"], text=text)
        except Exception:
            print("Callback acknowledgement failed", flush=True)
        telegram("sendMessage", chat_id=recipient, text=f"#{num} {text}")
    else:
        match = re.fullmatch(r"/edit ([0-9]{1,18}) (.+)", msg.get("text", ""), re.S)
        if match:
            num, note = match.groups()
            with tx() as db:
                changed = transition(db, int(num), "changes", "changes", feedback=note)
            telegram(
                "sendMessage",
                chat_id=recipient,
                text="Правки сохранены" if changed else "Версия неактивна",
            )


if __name__ == "__main__":
    while True:
        try:
            with tx() as db:
                offset = db.execute("SELECT offset FROM cursor_tg").fetchone()[0]
            for update in telegram(
                "getUpdates",
                offset=offset,
                timeout=25,
                allowed_updates='["message","callback_query"]',
            ):
                handle(update)
                with tx() as db:
                    db.execute(
                        "UPDATE cursor_tg SET offset=?", (update["update_id"] + 1,)
                    )
        except Exception as error:
            print("Polling error", type(error).__name__, flush=True)
            time.sleep(5)
