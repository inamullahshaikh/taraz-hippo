"""Makes a client secret for Hippo's SQL route (HIPPO_API.md section 12a) and puts it in Railway. Values reach Railway
only on stdin, and the production secret is never shown. Run it yourself, logged in to Railway (railway login), from
the repo's root; nothing deploys (--skip-deploys):

  C:\\Python314\\python.exe -I api\\sql_keys.py
      BOMapp: the secret into the bomapp service's HIPPO_CLIENT_SECRET, its SHA-256 into Hippo's BOMAPP_SECRET_SHA256.
      Then deploy Hippo, then bomapp.
  C:\\Python314\\python.exe -I api\\sql_keys.py dev [file]
      BOMapp on a laptop (bomapp-dev): its SHA-256 into Hippo's BOMAPP_DEV_SECRET_SHA256, the secret into [file]
      (written, never shown), or printed once when no file is given. Then deploy Hippo.

Standard library only; not part of Hippo's image."""
import hashlib
import secrets
import subprocess
import sys
from pathlib import Path

WHERE = "--project 09deaffb-42d3-4f6b-abe8-4f49c5e90155 --environment production"   # Hippo's Railway project


def railway_set(service, name, value):
    r = subprocess.run(f"railway variable set {name} --stdin --skip-deploys {WHERE} --service {service}",
                       input=value, text=True, shell=True, capture_output=True, check=False)   # a value: stdin only
    if r.returncode:
        sys.exit(f"Railway refused {name} on {service}: {r.stderr.strip()}")
    print(f"set  {service} {name}")


secret = secrets.token_hex(32)
digest = hashlib.sha256(secret.encode()).hexdigest()
if sys.argv[1:2] == ["dev"]:
    railway_set("Hippo", "BOMAPP_DEV_SECRET_SHA256", digest)
    if len(sys.argv) > 2:
        Path(sys.argv[2]).write_text(secret, encoding="ascii")
        print(f"bomapp-dev's secret is in {sys.argv[2]}; deploy Hippo, then use it in the laptop's DATABASE_URL")
    else:
        print(f"bomapp-dev's secret, for the laptop's DATABASE_URL (shown once): {secret}")
else:
    railway_set("bomapp", "HIPPO_CLIENT_SECRET", secret)
    railway_set("Hippo", "BOMAPP_SECRET_SHA256", digest)
    print("Done: deploy Hippo, then bomapp")
