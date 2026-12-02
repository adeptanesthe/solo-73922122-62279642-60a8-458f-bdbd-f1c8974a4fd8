import os
import sqlite3

from flask import Flask, g, jsonify, redirect, render_template, request, url_for

from . import db, service
from .planner import Reject


def create_app(db_path=None):
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or os.environ.get(
        "TOUPUP_DB", os.path.join(os.path.dirname(__file__), "..", "data", "desk.sqlite3")
    )
    app.json.ensure_ascii = False

    db.init_db(app.config["DB_PATH"])
    boot = db.connect(app.config["DB_PATH"])
    try:
        db.seed_demo(boot)
    finally:
        boot.close()

    def get_conn():
        if "conn" not in g:
            g.conn = db.connect(app.config["DB_PATH"])
        return g.conn

    @app.teardown_appcontext
    def close_conn(_exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    @app.context_processor
    def inject_helpers():
        return {"money": service.money,
                "flash": request.args.get("flash", "")}

    def page(trial=None, error=None, status=200):
        return render_template("index.html", s=service.state(get_conn()),
                               trial=trial, error=error), status

    @app.get("/")
    def index():
        return page()

    @app.post("/trial")
    def trial():
        try:
            result = service.create_trial(get_conn())
            return page(trial=result)
        except Reject as exc:
            return page(error=str(exc), status=400)

    @app.post("/issue")
    def issue():
        try:
            service.issue_trial(get_conn(), request.form.get("token", ""))
            return redirect(url_for("index", flash="issued"))
        except Reject as exc:
            return page(error=str(exc), status=409)

    @app.post("/fill")
    def fill():
        try:
            service.fill_order(
                get_conn(),
                int(request.form.get("order_id", "0")),
                int(request.form.get("lots", "0")),
            )
            return redirect(url_for("index", flash="filled"))
        except (Reject, ValueError) as exc:
            return page(error=str(exc), status=400)

    @app.post("/cancel")
    def cancel():
        try:
            raw = request.form.get("lots", "").strip()
            service.cancel_order(
                get_conn(),
                int(request.form.get("order_id", "0")),
                int(raw) if raw else None,
            )
            return redirect(url_for("index", flash="cancelled"))
        except (Reject, ValueError) as exc:
            return page(error=str(exc), status=400)

    @app.post("/setup")
    def setup():
        try:
            service.configure_book(
                get_conn(),
                request.form.get("cash", ""),
                [request.form.getlist(field) for field in
                 ("code", "held", "target", "lot_size", "price")],
            )
            return redirect(url_for("index", flash="setup"))
        except Reject as exc:
            return page(error=str(exc), status=400)

    @app.post("/reset-demo")
    def reset_demo():
        service.reset_demo(get_conn())
        return redirect(url_for("index", flash="demo"))

    @app.post("/targets")
    def update_targets():
        try:
            service.update_targets(
                get_conn(),
                request.form.getlist("code"),
                request.form.getlist("target"),
            )
            return redirect(url_for("index", flash="targets"))
        except Reject as exc:
            return page(error=str(exc), status=400)

    @app.get("/api/state")
    def api_state():
        return jsonify(service.state(get_conn()))

    @app.errorhandler(sqlite3.OperationalError)
    def db_busy(exc):
        return render_template("error.html", message=f"数据库正忙，请重试：{exc}"), 503

    return app
