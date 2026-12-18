"""One-time email recovery codes. Password recovery never disables two-step sign-in."""
import re
import time

from . import db, mailer
from .config import settings
from .security import hash_password, new_token, token_hash

LIFETIME = 15 * 60


def request_reset(username):
    if not (settings.gmail_user and settings.gmail_password):
        return
    code = new_token()
    digest = token_hash(code)
    now = int(time.time())
    with db.tx() as con:
        con.execute("DELETE FROM password_resets WHERE expires_at<=?", (now,))
        user = con.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if not user or not db.user_can_run(user) or not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", user["email"]):
            return
        # Do not replace a still-valid code: unauthenticated requests cannot invalidate it.
        if con.execute("SELECT 1 FROM password_resets WHERE user_id=?", (user["id"],)).fetchone():
            return
        con.execute("INSERT INTO password_resets VALUES (?,?,?)", (user["id"], digest, now + LIFETIME))
    # Code is pasted into the form instead of a URL so proxy/access logs and link scanners never see it.
    # Do not take the destination address from the unauthenticated request.
    # Keep the cooldown even on delivery failure to prevent repeated SMTP attempts.
    mailer.send(user["email"], "Fare Watcher password reset",
                f"<p>Enter this code on the Fare Watcher reset password page:</p><p><code>{code}</code></p>"
                "<p>It expires in 15 minutes and can be used once. If you did not request this, ignore this email.</p>")


def complete(code, new_password):
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", code):
        return False
    digest = token_hash(code)
    with db.tx() as con:
        user = con.execute(
            "SELECT u.* FROM users u JOIN password_resets r ON r.user_id=u.id "
            "WHERE r.token_hash=? AND r.expires_at>?", (digest, int(time.time()))).fetchone()
        if not user or not db.user_can_run(user):
            return False
        # Updating the password deletes the code via the trigger in the same transaction.
        con.execute("UPDATE users SET pw_hash=?, must_change_pw=0 WHERE id=?",
                    (hash_password(new_password), user["id"]))
        con.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
    return True
