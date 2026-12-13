"""The bot image is built with `COPY . .` from the checkout, so anything in
the repo root that .dockerignore doesn't name ends up inside it. On the
server that includes `make deploy-diff`'s number dumps (every member's stats
by id) and a live SQLite database's -wal/-shm side files."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _patterns() -> set[str]:
    lines = (ROOT / ".dockerignore").read_text().splitlines()
    return {ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")}


def test_local_scratch_and_db_side_files_stay_out_of_the_image():
    missing = {".deploy-diff/", "ux-walk/", "*.db", "*.db-wal", "*.db-shm",
               ".env", ".git/", ".claude/", ".pytest_cache/"} - _patterns()
    assert not missing, f".dockerignore must exclude {sorted(missing)}"
