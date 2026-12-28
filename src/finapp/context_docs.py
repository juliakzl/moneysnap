"""Local gitignored life/decision context files for the finance agent.

`context/profile.md` holds structured personal, work, tax, insurance, and
housing context. Additional markdown/text notes (e.g. summarized contracts or
PKV quotes) can be placed in `context/` and read on demand via agent tools.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from finapp.config import CONTEXT_DIR, PROFILE_EXAMPLE_PATH, PROFILE_PATH

ALLOWED_EXTS = {".md", ".txt"}


def _read_text(path: str | Path) -> str | None:
    p = Path(path)
    if not p.is_file():
        return None
    content = p.read_text(encoding="utf-8")
    return content if content.strip() else None


def load_profile() -> str:
    """Return context/profile.md, seeding it from profile.example.md if missing."""
    profile_p = Path(PROFILE_PATH)
    example_p = Path(PROFILE_EXAMPLE_PATH)
    profile_p.parent.mkdir(parents=True, exist_ok=True)
    if not profile_p.exists() and example_p.exists():
        shutil.copyfile(example_p, profile_p)
    return _read_text(profile_p) or _read_text(example_p) or ""


def save_profile(content: str) -> dict:
    """Atomically write the complete context/profile.md file."""
    text = (content or "").strip()
    if len(text) < 40:
        return {"error": "Profile content is too short — pass the complete file, not a fragment."}
    profile_p = Path(PROFILE_PATH)
    profile_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = str(profile_p) + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text.rstrip() + "\n")
    os.replace(tmp_path, profile_p)
    return {"ok": True, "path": PROFILE_PATH, "chars": len(text)}


def list_context_docs() -> list[dict]:
    """List readable markdown/text files inside context/ (excluding *.example.*)."""
    root = Path(CONTEXT_DIR)
    if not root.is_dir():
        return []
    docs = []
    for p in sorted(root.iterdir()):
        if not p.is_file():
            continue
        if p.suffix.lower() not in ALLOWED_EXTS:
            continue
        if ".example." in p.name:
            continue
        docs.append({
            "name": p.name,
            "bytes": p.stat().st_size,
        })
    return docs


def read_context_doc(name: str) -> dict:
    """Read a single context document inside context/ safely."""
    clean = Path(name or "").name
    if not clean or clean != name or Path(clean).suffix.lower() not in ALLOWED_EXTS:
        return {"error": "Provide a plain .md or .txt filename inside context/."}
    root = Path(CONTEXT_DIR).resolve()
    target = (root / clean).resolve()
    if target.parent != root or not target.is_file():
        return {"error": f"Context document '{clean}' not found."}
    return {
        "name": clean,
        "content": target.read_text(encoding="utf-8"),
    }
