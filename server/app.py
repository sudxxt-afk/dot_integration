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
    CREATE TABLE IF NOT EXISTS dialog(id INTEGER PRIMARY KEY,target INTEGER);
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
        telegram(
            "sendMessage",
            chat_id=recipient,
            text=f"{display_account()} · {slug} · v{rev} · #{pid}\n\n{caption}",
            reply_markup=options(pid),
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


REVIEW = "📝 На проверке"
READY = "✅ Одобрено"
CHANGES = "✏️ На доработке"
INFO = "⚙️ Статус"
IMPORT = "📥 Загрузить ZIP"
CANCEL = "↩️ В меню"
FILTER = {REVIEW: "review", READY: "approved", CHANGES: "changes"}


def menu(text="Выберите действие"):
    keyboard = [[REVIEW, READY], [CHANGES, IMPORT], [INFO, CANCEL]]
    telegram(
        "sendMessage",
        chat_id=owner(),
        text=text,
        reply_markup=json.dumps(
            dict(keyboard=keyboard, resize_keyboard=True, is_persistent=True)
        ),
    )


def display_account():
    return "Черновик" if ACCOUNT == "preview_only" else "@" + ACCOUNT


def options(pid):
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": label, "callback_data": f"{key}:{pid}"}]
                for key, label in (
                    ("ok", "✅ Одобрить"),
                    ("edit", "✏️ Доработать"),
                    ("no", "❌ Отклонить"),
                )
            ]
        }
    )


def pending(pid=None):
    with tx() as db:
        if pid is not None:
            db.execute("INSERT OR REPLACE INTO dialog VALUES(1,?)", (pid,))
        row = db.execute("SELECT target FROM dialog WHERE id=1").fetchone()
        return row[0] if row else 0


def preview(pid):
    with tx() as db:
        row = db.execute(
            "SELECT * FROM posts WHERE account=? AND id=?", (ACCOUNT, pid)
        ).fetchone()
        if not row or row["state"] not in FILTER.values():
            return menu("Эта версия уже неактивна.")
        files = [
            x[0]
            for x in db.execute(
                "SELECT data FROM slides WHERE post=? ORDER BY pos", (pid,)
            )
        ]
    media = [dict(type="photo", media=f"attach://s{i}") for i in range(len(files))]
    telegram(
        "sendMediaGroup",
        chat_id=owner(),
        media=json.dumps(media),
        files={
            f"s{i}": (f"{i + 1:02}.png", b, "image/png") for i, b in enumerate(files)
        },
    )
    extra = {"reply_markup": options(pid)} if row["state"] == "review" else {}
    if row["state"] == "changes":
        extra = {
            "reply_markup": json.dumps(
                {
                    "inline_keyboard": [
                        [dict(text="Написать замечания", callback_data=f"note:{pid}")]
                    ]
                }
            )
        }
    telegram(
        "sendMessage",
        chat_id=owner(),
        text=f"#{pid} · {row['slug']} · v{row['rev']}\n\n{row['caption']}",
        **extra,
    )


def import_zip(data):
    import zipfile, hashlib
    from starlette.datastructures import UploadFile as LocalFile

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        if (
            len(names) > 50
            or len(set(names)) != len(names)
            or sum(x.file_size for x in z.infolist()) > 65000000
        ):
            raise ValueError()
        images = sorted(
            n
            for n in names
            if n.lower().endswith(".png") and "preview" not in n.lower()
        )
        if (
            images != [f"{i + 1:02}.png" for i in range(len(images))]
            or not 2 <= len(images) <= 10
        ):
            raise ValueError()
        if z.getinfo("caption.txt").file_size > 15000:
            raise ValueError()
        caption = z.read("caption.txt").decode("utf-8-sig").strip()
        files = [LocalFile(io.BytesIO(z.read(n)), filename=n) for n in images]
    return upload("dot-" + hashlib.sha256(data).hexdigest()[:16], 1, caption, files)


def handle(update):
    cb = update.get("callback_query", {})
    msg = cb.get("message", {}) if cb else update.get("message", {})
    sender = (cb or msg).get("from", {}).get("id")
    chat = msg.get("chat", {})
    if (
        not sender
        or sender != chat.get("id")
        or chat.get("type", "private") != "private"
    ):
        return
    recipient = owner()
    text = msg.get("text", "").strip()
    if not recipient:
        if (
            cb
            or chat.get("type") != "private"
            or not secrets.compare_digest(
                text.removeprefix("/start ").encode(), PAIR_CODE.encode()
            )
        ):
            return
        with tx() as db:
            if not db.execute(
                "INSERT OR IGNORE INTO binding VALUES(1,?)", (sender,)
            ).rowcount:
                return
        return menu(
            "Telegram подключён к Dot Carousel. Подтверждайте каждую версию отдельно."
        )
    if sender != recipient:
        return
    if cb:
        match = re.fullmatch(
            r"(ok|edit|no|view|note):([0-9]{1,18})", cb.get("data", "")
        )
        if not match:
            return
        action, num = match.groups()
        pid = int(num)
        try:
            telegram("answerCallbackQuery", callback_query_id=cb["id"])
        except Exception:
            pass
        if action == "view":
            return preview(pid)
        state, notice = {
            "ok": ("approved", "Версия одобрена"),
            "no": ("rejected", "Версия отклонена"),
            "edit": ("changes", "Напишите замечания следующим сообщением."),
            "note": ("changes", "Напишите замечания следующим сообщением."),
        }[action]
        with tx() as db:
            changed = transition(
                db, pid, "changes" if action == "note" else "review", state
            )
            if changed:
                db.execute(
                    "INSERT OR REPLACE INTO dialog VALUES(1,?)",
                    (pid if state == "changes" else 0,),
                )
        return menu(f"#{pid} · " + (notice if changed else "Кнопка уже неактивна"))
    if text in FILTER:
        pending(0)
        rows = [p for p in queue() if p["state"] == FILTER[text]][:30]
        if not rows:
            return menu(text + " · пока пусто")
        keys = [
            [
                dict(
                    text=f"#{p['id']} · {p['caption'][:35]} · v{p['rev']}",
                    callback_data=f"view:{p['id']}",
                )
            ]
            for p in rows
        ]
        return telegram(
            "sendMessage",
            chat_id=recipient,
            text=text,
            reply_markup=json.dumps(dict(inline_keyboard=keys)),
        )
    if text == INFO:
        pending(0)
        rows = queue()
        status = "включена" if os.getenv("ENABLE_CLAIM") == "1" else "выключена"
        return menu(
            "ИИ в деле · очередь\n"
            + "\n".join(
                f"{k} · {sum(p['state'] == v for p in rows)}" for k, v in FILTER.items()
            )
            + f"\nВыдача на публикацию {status}.\nИмпорт из Dot — ZIP через кнопку."
        )
    if text == IMPORT:
        pending(-1)
        return menu(
            "Прикрепите ZIP из Dot до 19 МБ. Внутри — 01.png, 02.png и далее, а также caption.txt."
        )
    if text == CANCEL or text.startswith("/start"):
        pending(0)
        return menu()
    pid = pending()
    if pid == -1 and msg.get("document"):
        doc = msg["document"]
        if doc.get("file_size", 99999999) > 19000000 or not doc.get(
            "file_name", ""
        ).lower().endswith(".zip"):
            return menu("Нужен ZIP до 19 МБ.")
        try:
            path = telegram("getFile", file_id=doc["file_id"])["file_path"]
            r = httpx.get(
                f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=45
            )
            r.raise_for_status()
            import_zip(r.content)
        except HTTPException as e:
            return menu(
                "Этот ZIP уже в очереди."
                if e.status_code == 409
                else "Не удалось принять выпуск. Проверьте очередь и файлы."
            )
        except Exception:
            return menu("Проверьте архив и повторите загрузку.")
        pending(0)
        return
    if pid > 0 and text:
        with tx() as db:
            changed = transition(db, pid, "changes", "changes", feedback=text)
            db.execute("DELETE FROM dialog WHERE id=1")
        return menu(
            f"Правки к #{pid} сохранены." if changed else "Версия уже неактивна."
        )
    return menu()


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
