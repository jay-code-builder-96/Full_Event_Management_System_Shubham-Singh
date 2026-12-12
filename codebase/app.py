import csv, io, os, secrets, segno, sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from flask import Flask, Response, abort, flash, redirect, render_template, request, session, url_for

PG = os.getenv("DATABASE_URL")
ON_VERCEL = bool(os.getenv("VERCEL"))

EVENTS = """SELECT e.*, (SELECT COUNT(*) FROM regs r WHERE r.event_id=e.id AND r.status='confirmed') AS taken,
 (SELECT COUNT(*) FROM regs r WHERE r.event_id=e.id AND r.status='waitlist') AS waiting FROM events e"""


def now():  # IST
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%dT%H:%M")


@contextmanager
def db():
    """One transaction. Yields run(sql, args) -> list of dict rows."""
    if PG:
        import psycopg
        from psycopg.rows import dict_row
        con = psycopg.connect(PG, row_factory=dict_row)
    else:
        con = sqlite3.connect("/tmp/events.db" if ON_VERCEL else "events.db", isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")  # one writer at a time

    def run(sql, args=()):
        cur = con.execute(sql.replace("?", "%s") if PG else sql, args)
        return [dict(r) for r in cur.fetchall()] if cur.description else []

    try:
        yield run
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db():
    pk = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    with db() as q:
        q(f"""CREATE TABLE IF NOT EXISTS events(id {pk}, title TEXT, venue TEXT, starts TEXT,
              minutes INTEGER, capacity INTEGER, about TEXT, notice TEXT, published INTEGER)""")
        q(f"""CREATE TABLE IF NOT EXISTS regs(id {pk}, event_id INTEGER, name TEXT, email TEXT,
              roll TEXT, code TEXT UNIQUE, status TEXT, attended INTEGER DEFAULT 0,
              UNIQUE(event_id, email))""")
        if not q("SELECT id FROM events LIMIT 1"):
            day = datetime.now() + timedelta(days=5)
            for title, venue, hour, cap, about in [
                ("CodeSprint Hackathon", "Lab 3", 10, 2, "Build and demo a working app in teams."),
                ("AI Workshop", "Seminar Hall", 11, 60, "Hands-on introduction to using AI APIs."),
                ("Cultural Night", "Main Auditorium", 17, 300, "Music, dance and drama by student clubs."),
            ]:
                q("INSERT INTO events(title,venue,starts,minutes,capacity,about,notice,published) VALUES(?,?,?,?,?,?,?,1)",
                  (title, venue, day.strftime(f"%Y-%m-%dT{hour:02d}:00"), 120, cap, about, ""))


def promote(q, eid):
    """Fill free seats from the waitlist, first come first served."""
    e = q(EVENTS + " WHERE e.id=?", (eid,))[0]
    for r in q("SELECT id FROM regs WHERE event_id=? AND status='waitlist' ORDER BY id", (eid,))[:max(0, e["capacity"] - e["taken"])]:
        q("UPDATE regs SET status='confirmed' WHERE id=?", (r["id"],))


def home():
    s = request.args.get("s", "").strip()
    with db() as q:
        events = q(EVENTS + " WHERE published=1 AND LOWER(title) LIKE ? ORDER BY starts", (f"%{s.lower()}%",))
    return render_template("index.html", page="home", events=events, s=s)


def event(eid):
    with db() as q:
        if PG and request.method == "POST":
            q("SELECT id FROM events WHERE id=? FOR UPDATE", (eid,))  # stops overbooking
        found = q(EVENTS + " WHERE e.id=? AND published=1", (eid,))
        if not found:
            abort(404)
        e = found[0]
        if request.method == "POST":
            name, email, roll = (request.form.get(k, "").strip()[:100] for k in ("name", "email", "roll"))
            email = email.lower()
            start = datetime.fromisoformat(e["starts"])
            end = start + timedelta(minutes=e["minutes"])
            mine = q("SELECT e.* FROM regs r JOIN events e ON e.id=r.event_id WHERE r.email=? AND r.status='confirmed'", (email,))
            clash = next((o for o in mine if o["id"] != eid and datetime.fromisoformat(o["starts"]) < end
                          and start < datetime.fromisoformat(o["starts"]) + timedelta(minutes=o["minutes"])), None)
            if not (name and "@" in email and roll):
                flash("Enter your name, a valid email and roll number.")
            elif e["starts"] <= now():
                flash("Registration has closed because the event has started.")
            elif q("SELECT id FROM regs WHERE event_id=? AND email=?", (eid, email)):
                flash("This email is already registered for this event.")
            elif clash:
                flash(f"Time clash with {clash['title']}. Cancel that ticket first.")
            else:
                status = "confirmed" if e["taken"] < e["capacity"] else "waitlist"
                code = secrets.token_urlsafe(9)
                q("INSERT INTO regs(event_id,name,email,roll,code,status) VALUES(?,?,?,?,?,?)",
                  (eid, name, email, roll, code, status))
                session["mine"] = (session.get("mine", []) + [code])[-20:]
                return redirect(url_for("ticket", code=code))
    return render_template("index.html", page="event", e=e)


def ticket(code):
    with db() as q:
        rows = q("SELECT r.*, e.title, e.venue, e.starts, e.notice FROM regs r JOIN events e ON e.id=r.event_id WHERE code=?", (code,))
        if not rows:
            abort(404)
        t = rows[0]
        if request.method == "POST" and not t["attended"]:
            if PG:
                q("SELECT id FROM events WHERE id=? FOR UPDATE", (t["event_id"],))
            q("DELETE FROM regs WHERE code=?", (code,))
            promote(q, t["event_id"])
            flash("Registration cancelled.")
            return redirect("/")
    qr = segno.make(url_for("checkin", code=code, _external=True)).svg_data_uri(scale=5)
    return render_template("index.html", page="ticket", t=t, qr=qr)


def mine():
    with db() as q:
        rows = [r for c in session.get("mine", []) for r in
                q("SELECT code, status, title FROM regs r JOIN events e ON e.id=r.event_id WHERE code=?", (c,))]
    return render_template("index.html", page="mine", rows=rows)


ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD") or (None if ON_VERCEL else "admin123")


def is_admin():
    return session.get("admin", False)


def admin():
    if request.method == "POST" and not is_admin():
        if ADMIN_PASSWORD and secrets.compare_digest(request.form.get("password", "").encode(), ADMIN_PASSWORD.encode()):
            session["admin"] = True
        else:
            flash("Wrong password.")
        return redirect("/admin")
    if not is_admin():
        return render_template("index.html", page="login")
    with db() as q:
        events = q(EVENTS + " ORDER BY starts")
    return render_template("index.html", page="dashboard", events=events)


def edit(eid):
    if not is_admin():
        return redirect("/admin")
    with db() as q:
        found = q("SELECT * FROM events WHERE id=?", (eid,))
        e = found[0] if found else {"minutes": 60, "capacity": 50, "published": 1}
        if request.method == "POST":
            f = request.form
            try:
                vals = [f["title"].strip(), f["venue"].strip(), datetime.fromisoformat(f["starts"]).strftime("%Y-%m-%dT%H:%M"),
                        max(1, int(f["minutes"])), max(1, int(f["capacity"])), f["about"], f["notice"], int("published" in f)]
            except ValueError:
                abort(400)
            if found:
                q("UPDATE events SET title=?,venue=?,starts=?,minutes=?,capacity=?,about=?,notice=?,published=? WHERE id=?", vals + [eid])
                promote(q, eid)
            else:
                q("INSERT INTO events(title,venue,starts,minutes,capacity,about,notice,published) VALUES(?,?,?,?,?,?,?,?)", vals)
            flash("Event saved.")
            return redirect("/admin")
    return render_template("index.html", page="edit", e=e)


def people(eid):
    if not is_admin():
        return redirect("/admin")
    with db() as q:
        rows = q("SELECT * FROM regs WHERE event_id=? ORDER BY id", (eid,))
    if "csv" in request.args:
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["name", "email", "roll", "status", "attended"])
        for r in rows:  # leading quote blocks spreadsheet formula injection
            w.writerow(["'" + v if v.startswith(("=", "+", "-", "@")) else v for v in (r["name"], r["email"], r["roll"])] + [r["status"], r["attended"]])
        return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=participants.csv"})
    return render_template("index.html", page="people", rows=rows)


def checkin(code):
    if not is_admin():
        flash("Sign in as organiser, then scan the QR again.")
        return redirect("/admin")
    with db() as q:
        rows = q("SELECT * FROM regs WHERE code=?", (code,))
        if not rows:
            abort(404)
        r = rows[0]
        if request.method == "POST":
            done = q("UPDATE regs SET attended=1 WHERE code=? AND attended=0 AND status='confirmed' RETURNING id", (code,))
            flash("Checked in." if done else "Not allowed: already used or not confirmed.")
            return redirect(url_for("people", eid=r["event_id"]))
    return render_template("index.html", page="checkin", r=r)


app = Flask(__name__, static_folder="public", static_url_path="")
app.secret_key = os.getenv("SECRET_KEY") or (secrets.token_hex() if ON_VERCEL else "local-dev-key")
ready = False


@app.before_request
def setup():
    global ready
    session.setdefault("csrf", secrets.token_hex(8))
    if request.method == "POST" and request.form.get("csrf") != session["csrf"]:
        abort(400)
    if not ready:
        init_db()
        ready = True


@app.context_processor
def csrf_token():
    return {"csrf": session.get("csrf")}


both = ["GET", "POST"]
app.add_url_rule("/", view_func=home)
app.add_url_rule("/event/<int:eid>", view_func=event, methods=both)
app.add_url_rule("/ticket/<code>", view_func=ticket, methods=both)
app.add_url_rule("/mine", view_func=mine)
app.add_url_rule("/admin", view_func=admin, methods=both)
app.add_url_rule("/admin/edit/<int:eid>", view_func=edit, methods=both)
app.add_url_rule("/admin/people/<int:eid>", view_func=people)
app.add_url_rule("/checkin/<code>", view_func=checkin, methods=both)

if __name__ == "__main__":
    app.run(debug=True)
