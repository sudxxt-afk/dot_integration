import os, tempfile, sys
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient

tmp = tempfile.TemporaryDirectory()
os.environ.update(
    DB_PATH=tmp.name + "/db",
    OWNER_ID="123",
    QUEUE_KEY="x" * 40,
    BOT_TOKEN="offline",
    IG_ACCOUNT="example",
    ENABLE_CLAIM="0",
)
import app

events = []


def mock(method, **kw):
    events.append((method, kw))
    return {}


app.telegram = mock
c = TestClient(app.api)
assert c.get("/posts").status_code == 401
c.headers["Authorization"] = "Bearer " + app.KEY
imgs = [Path(path).read_bytes() for path in sys.argv[1:]]
assert len(imgs) == 2


def send(rev, images=imgs):
    return c.post(
        "/posts",
        data=dict(slug="test", rev=rev, caption="Тест"),
        files=[
            ("slides", (f"{i:02}.png", b, "image/png")) for i, b in enumerate(images, 1)
        ],
    )


def click(action, pid, who=123):
    app.handle(
        {
            "callback_query": {
                "from": {"id": who},
                "id": "test",
                "message": {"chat": {"id": 123}},
                "data": f"{action}:{pid}",
            }
        }
    )


def last():
    return c.get("/posts").json()[0]


assert send(1, [imgs[0], b"bad"]).status_code == 422
res = send(1)
assert res.status_code == 200, res.text[:250]
assert [m for m, _ in events] == ["sendMediaGroup", "sendMessage"]
assert send(1).status_code == 409
assert all(c.get(f"/posts/1/slides/{i}").content == b for i, b in enumerate(imgs, 1))
click("ok", 1, 987)
assert last()["state"] == "review"
click("edit", 1)
app.handle(
    {
        "message": {
            "from": {"id": 123},
            "chat": {"id": 123},
            "text": "Шрифт крупнее",
        }
    }
)
assert last()["feedback"] == "Шрифт крупнее"
assert send(2).status_code == 200
click("ok", 1)
assert last()["state"] == "review"
click("ok", 2)
assert last()["state"] == "approved"
assert c.post("/posts/2/claim").status_code == 403
assert send(3).status_code == 200
os.environ["ENABLE_CLAIM"] = "1"
assert c.post("/posts/2/claim").status_code == 409
assert c.post("/posts/3/claim").status_code == 409
click("ok", 3)
with ThreadPoolExecutor(2) as pool:
    assert sorted(
        pool.map(lambda _: c.post("/posts/3/claim").status_code, range(2))
    ) == [200, 409]
assert c.post("/posts/3/result").json()["state"] == "unknown"
assert c.post("/posts/3/claim").status_code == 409
assert send(4).status_code == 409
print("OK: offline queue, files, owner, revisions, double claim, unknown result")


def fail(method, **kw):
    raise RuntimeError("offline")


app.telegram = fail
with app.tx() as db:
    db.execute("UPDATE posts SET slug='previous'")
assert send(1).status_code == 502
assert last()["state"] == "failed"
app.telegram = mock
assert send(2).status_code == 200
click("no", 5)
assert last()["state"] == "rejected"
with app.tx() as db:
    db.execute("UPDATE posts SET slug='second' WHERE slug='test'")
assert send(1).status_code == 200
click("ok", 6)
assert c.post("/posts/6/claim").status_code == 200
app.telegram = fail
assert c.post(
    "/posts/6/result", data={"link": "https://www.instagram.com/p/example/"}
).json() == {"state": "published", "notified": False}
assert c.post("/posts/6/claim").status_code == 409
print("OK: rejection, Telegram failures, no repeat")

app.telegram = mock
app.FIXED_OWNER = 0
app.PAIR_CODE = "test-code-for-offline"
assert send(1).status_code == 503


def start(user, code, kind="private"):
    app.handle(
        {
            "message": {
                "from": {"id": user},
                "chat": {"id": user, "type": kind},
                "text": "/start " + code,
            }
        }
    )


start(555, "wrong")
start(555, app.PAIR_CODE, "group")
assert not app.owner()
start(123, app.PAIR_CODE)
start(555, app.PAIR_CODE)
assert app.owner() == 123
print("OK: private pairing, no takeover")

import io, json, zipfile


def press(text):
    app.handle(
        {
            "message": {
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123},
                "text": text,
            }
        }
    )


press(app.INFO)
buttons = json.loads(events[-1][1]["reply_markup"])["keyboard"]
assert [app.REVIEW, app.READY] in buttons
press(app.IMPORT)
assert app.pending() == -1
press(app.CANCEL)
assert app.pending() == 0
z = io.BytesIO()
with zipfile.ZipFile(z, "w") as archive:
    for i, img in enumerate(imgs, 1):
        archive.writestr(f"{i:02}.png", img)
    archive.writestr("caption.txt", "Проверка кнопок")
pid = app.import_zip(z.getvalue())["id"]
press(app.REVIEW)
assert f"view:{pid}" in events[-1][1]["reply_markup"]
click("view", pid)
assert f"edit:{pid}" in events[-1][1]["reply_markup"]
click("edit", pid)
press("Исправить подзаголовок")
assert last()["feedback"] == "Исправить подзаголовок"
assert app.pending() == 0
print("OK: button menu, ZIP, preview, feedback")
