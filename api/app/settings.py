"""All settings come from the environment (Railway service variables; a local .env never goes in Git)."""
import os

import psycopg
from psycopg.conninfo import conninfo_to_dict

e = os.environ.get


class S:
    DATABASE_URL = e("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/railway")
    ENVIRONMENT = e("ENVIRONMENT", "local")                 # local, production
    PUBLIC_URL = e("PUBLIC_URL", "http://localhost:8000").rstrip("/")
    SECRET_KEY = e("SECRET_KEY", "dev-only-not-secret")
    SESSION_HOURS = float(e("SESSION_HOURS", "12"))
    DEV_LOGIN = e("DEV_LOGIN", "0") == "1"                  # sign in by email, no provider: local and tests only
    # Anyone an admin added (users table) may sign in, from any domain. An address at one of these company domains
    # must come from the company's own Google Workspace (hd claim): a personal Google account can't use it.
    COMPANY_DOMAINS = [d.strip().lower() for d in e("COMPANY_DOMAINS", "taraztechnologies.com,taraz.tech").split(",") if d.strip()]

    # Microsoft 365 (Entra ID): only the tenants listed here. Other tenants' admins can put any address on an account,
    # so outside people sign in with Google.
    MS_TENANT_IDS = [t.strip() for t in e("MS_TENANT_ID", "").split(",") if t.strip()]
    MS_CLIENT_ID = e("MS_CLIENT_ID", "")
    MS_CLIENT_SECRET = e("MS_CLIENT_SECRET", "")
    GOOGLE_CLIENT_ID = e("GOOGLE_CLIENT_ID", "")
    GOOGLE_CLIENT_SECRET = e("GOOGLE_CLIENT_SECRET", "")

    # Hippo (file 6): one database login per level. The Hippo connector and People page are off until these are set.
    HIPPO_READ_URL = e("HIPPO_READ_URL", "")
    HIPPO_WRITE_URL = e("HIPPO_WRITE_URL", "")
    HIPPO_ADMIN_URL = e("HIPPO_ADMIN_URL", "")
    # SQL for apps with their own Postgres login (sql.py, HIPPO_API.md section 12a)
    SQL_PORT = int(e("SQL_PORT", "8001"))                   # private network only: never a domain on it; 0 = off
    BOMAPP_DATABASE_URL = e("BOMAPP_DATABASE_URL", "")      # BOMapp's login (file 11); only Hippo holds its password
    BOMAPP_SECRET_SHA256 = e("BOMAPP_SECRET_SHA256", "")    # SHA-256 of BOMapp's client secret (a,b while it changes)
    BOMAPP_DEV_SECRET_SHA256 = e("BOMAPP_DEV_SECRET_SHA256", "")   # the same for BOMapp on a laptop (bomapp-dev)
    # MongoDB and the object store (a Railway bucket; the AWS_* names are the ones its credentials come under).
    # Their APIs answer 503 until these are set: in Railway, references to the MongoDB service and the bucket.
    MONGO_URL = e("MONGO_URL", "")
    S3_ENDPOINT = e("AWS_ENDPOINT_URL", "")
    S3_BUCKET = e("AWS_S3_BUCKET_NAME", "")
    S3_KEY_ID = e("AWS_ACCESS_KEY_ID", "")
    S3_SECRET = e("AWS_SECRET_ACCESS_KEY", "")
    S3_REGION = e("AWS_DEFAULT_REGION", "auto")
    S3_URL_STYLE = e("AWS_S3_URL_STYLE", "virtual")      # path or virtual(-host)


def startup_problems():
    """Settings that must never reach production."""
    if S.ENVIRONMENT == "local":
        return []
    out = []
    if S.DEV_LOGIN:
        out.append("DEV_LOGIN=1 lets anyone sign in by typing an email: local only")
    if S.SECRET_KEY in ("", "dev-only-not-secret") or len(S.SECRET_KEY) < 32:
        out.append("SECRET_KEY must be a long random string")
    if not (S.MS_CLIENT_ID or S.GOOGLE_CLIENT_ID):
        out.append("no sign-in provider: set GOOGLE_CLIENT_ID or MS_CLIENT_ID")
    if S.MS_CLIENT_ID and not S.MS_TENANT_IDS:
        out.append("MS_TENANT_ID is required with MS_CLIENT_ID")
    if S.BOMAPP_DATABASE_URL:
        try:
            user = conninfo_to_dict(S.BOMAPP_DATABASE_URL).get("user")
        except psycopg.Error:
            user = None
        if user != "bomapp":
            out.append("BOMAPP_DATABASE_URL must log in as bomapp (file 11), never as one of Hippo's own logins")
    return out
