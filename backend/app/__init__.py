import os, secrets
from flask import Flask


def _load_dotenv():
    env_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))
    if not os.path.isfile(env_path):
        return
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def create_app(start_background=True):
    _load_dotenv()
    app = Flask(__name__)

    secret = os.getenv("SECRET_KEY")
    if not secret:
        if os.getenv("FLASK_ENV") == "production":
            raise RuntimeError("SECRET_KEY must be set in production")
        secret = secrets.token_hex(32)
        print("[security] SECRET_KEY not set; generated ephemeral session key for this run")

    app.secret_key = secret
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    if os.getenv("HTTPS", "0") == "1":
        app.config["SESSION_COOKIE_SECURE"] = True

    from . import database
    database.init_db()

    from .routes import bp
    app.register_blueprint(bp)

    if start_background:
        from . import blockchain, mqtt_client
        blockchain.start_worker()
        mqtt_client.start()

    return app
