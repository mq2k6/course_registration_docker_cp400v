"""Create random local secrets for Docker Compose (run once before `docker compose up`).

    python scripts/generate_secrets.py

Writes secrets/db_password.txt and secrets/jwt_secret.txt. These files are git-ignored
and must never be submitted or committed. Existing files are kept unless --force is given.
"""
import os
import pathlib
import secrets
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent / "secrets"
FILES = {"db_password.txt": 32, "jwt_secret.txt": 48}


def main() -> None:
    force = "--force" in sys.argv
    ROOT.mkdir(exist_ok=True)
    if os.name == "posix":
        ROOT.chmod(0o700)          # only you can list/open the folder on the host
    for name, nbytes in FILES.items():
        path = ROOT / name
        if path.exists() and not force:
            print(f"kept     {path.relative_to(ROOT.parent)}")
            continue
        path.write_text(secrets.token_urlsafe(nbytes), encoding="utf-8")
        if os.name == "posix":
            # Readable inside the containers (which run as non-root users); the 0700 folder
            # above still stops other users on the host from reaching it.
            path.chmod(0o644)
        print(f"created  {path.relative_to(ROOT.parent)}")
    print("Done. Note: changing db_password after the database volume exists requires "
          "`docker compose down -v` (wipes data) or ALTER ROLE inside Postgres.")


if __name__ == "__main__":
    main()
