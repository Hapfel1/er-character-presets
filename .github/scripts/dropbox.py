"""Supabase drop box of the community content repositories.

Usage: dropbox.py intake | publish <issue> | decline <issue>

intake: removes submissions that never finished uploading (1 hour), checks
each finished submission of this repository's kind (files decode, the data
parses with the save manager's own readers), opens a review issue labelled
"dropbox" and forwards new reports as issues labelled "report".
publish: on the "approved" label, writes the submission into the game's
folder, updates that game's index.json, pushes to main and deletes the
submission from Supabase. decline: deletes it without publishing.

Environment: SUPABASE_SERVICE_KEY, optional SUPABASE_URL, GITHUB_TOKEN, GITHUB_REPOSITORY and
CONTENT_KIND ("appearance" for the preset repository, "character" for the
library). ER content sits at the repository root, ds1/ds2/ds3 in folders.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import requests
from PIL import Image

# SUPABASE_URL points a test repository at the staging project
SUPABASE_URL = os.environ.get("SUPABASE_URL") or "https://rnsrvcfjzsgrgiwvsbub.supabase.co"
BUCKET = "submissions"
GITHUB_API = "https://api.github.com"
BOT = "github-actions[bot]"
MARKER = re.compile(
    r"<!-- dropbox:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}) -->"
)
GAME_NAMES = {
    "er": "Elden Ring",
    "ds1": "Dark Souls Remastered",
    "ds2": "Dark Souls II",
    "ds3": "Dark Souls III",
}
CHARACTER_SUFFIX = {"er": ".erc", "ds1": ".dsrc", "ds2": ".ds2c", "ds3": ".ds3c"}
SIGNED_URL_SECONDS = 7 * 24 * 3600
UNFINISHED_AFTER = timedelta(hours=1)
CHARACTER_MAX_BYTES = 32 * 1024 * 1024
METADATA_MAX_BYTES = 256 * 1024
FILE_STEMS = ("face", "body", "preview")

ROOT = Path.cwd()
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
Image.MAX_IMAGE_PIXELS = 40_000_000


class Rejected(Exception):
    """The submission's content is invalid; the message says why."""


# ------------------------------------------------------------------ http ----
def _supabase_headers() -> dict:
    key = os.environ["SUPABASE_SERVICE_KEY"]
    return {"apikey": key, "Authorization": f"Bearer {key}"}


def rest(method: str, path: str, **kw):
    r = requests.request(
        method,
        f"{SUPABASE_URL}/rest/v1/{path}",
        headers={**_supabase_headers(), **kw.pop("headers", {})},
        timeout=60,
        **kw,
    )
    r.raise_for_status()
    return r.json() if r.content else None


def storage(method: str, path: str, **kw) -> requests.Response:
    r = requests.request(
        method,
        f"{SUPABASE_URL}/storage/v1/{path}",
        headers=_supabase_headers(),
        timeout=120,
        **kw,
    )
    r.raise_for_status()
    return r


def gh(method: str, path: str, **kw):
    r = requests.request(
        method,
        f"{GITHUB_API}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}",
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github+json",
        },
        timeout=60,
        **kw,
    )
    if method == "POST" and path.startswith("git/refs") and r.status_code == 422:
        return None
    r.raise_for_status()
    return r.json() if r.content else None


# --------------------------------------------------------------- storage ----
def submission_files(sid: str) -> list[str]:
    rows = storage("POST", f"object/list/{BUCKET}", json={"prefix": f"{sid}/", "limit": 20}).json()
    return [f"{sid}/{row['name']}" for row in rows if row.get("id")]


def download(path: str) -> bytes:
    return storage("GET", f"object/{BUCKET}/{path}").content


def signed_url(path: str) -> str:
    data = storage(
        "POST", f"object/sign/{BUCKET}/{path}", json={"expiresIn": SIGNED_URL_SECONDS}
    ).json()
    return f"{SUPABASE_URL}/storage/v1{data['signedURL']}"


def delete_submission(sid: str) -> None:
    files = submission_files(sid)
    if files:
        storage("DELETE", f"object/{BUCKET}", json={"prefixes": files})
    rest("DELETE", f"submissions?id=eq.{sid}")


# ------------------------------------------------------------ validation ----
def check_image(data: bytes, name: str) -> None:
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
    except Exception as exc:
        raise Rejected(f"{name} is not a readable image") from exc


def tags_with_body_type(row: dict, appearance: object) -> list[str]:
    """row's tags with the body type tag read from a DS appearance in front
    and any chosen "male"/"female" tag dropped. ER tags stay as chosen."""
    tags = list(row["tags"])
    try:
        from er_save_manager.community_dropbox import body_type_tag
    except ImportError:
        return tags
    body = body_type_tag(row["game"], appearance)
    if not body:
        return tags
    return [body] + [t for t in tags if t.lower() not in ("male", "female")]


def check_appearance(game: str, data: bytes) -> dict:
    try:
        payload = json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise Rejected("data.json is not JSON") from exc
    if not isinstance(payload, dict) or payload.get("game") != game:
        raise Rejected("data.json is for another game")
    appearance = payload.get("appearance")
    if game == "er":
        from er_save_manager.parser.character_presets import FacePreset

        problem = FacePreset.dict_problem(appearance)
        if problem:
            raise Rejected(f"appearance: {problem}")
        return appearance
    module = {"ds1": "DSR", "ds2": "DS2", "ds3": "DS3"}[game]
    appearance_cls = __import__(
        f"er_save_manager.games.{module}.appearance", fromlist=["Appearance"]
    ).Appearance
    try:
        appearance_cls.from_json(appearance)
    except ValueError as exc:
        raise Rejected(f"appearance: {exc}") from exc
    return appearance


def check_character_file(game: str, path: Path) -> None:
    try:
        if game == "er":
            from er_save_manager.transfer.character_ops import CharacterOperations

            CharacterOperations.read_erc(path)
        elif game == "ds1":
            from er_save_manager.games.DSR.character_ops import read_character_file

            read_character_file(path)
        elif game == "ds2":
            from er_save_manager.games.DS2.character_ops import DS2CharacterOperations

            DS2CharacterOperations.read_export(path)
        else:
            from er_save_manager.games.DS3.character_ops import parse_character_file

            parse_character_file(path)
    except ValueError as exc:
        raise Rejected(f"character file: {exc}") from exc


def unpack_character(game: str, data: bytes, dest: Path) -> tuple[Path, dict]:
    """(character file, metadata) of a data.bin zip, extracted flat into dest."""
    suffix = CHARACTER_SUFFIX[game]
    want = {f"character{suffix}": CHARACTER_MAX_BYTES, "metadata.json": METADATA_MAX_BYTES}
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise Rejected("data.bin is not a zip") from exc
    with zf:
        infos = zf.infolist()
        if sorted(i.filename for i in infos) != sorted(want):
            raise Rejected(f"data.bin must hold exactly {', '.join(sorted(want))}")
        for info in infos:
            if info.file_size > want[info.filename]:
                raise Rejected(f"{info.filename} is too large")
            (dest / info.filename).write_bytes(zf.read(info))
    character = dest / f"character{suffix}"
    check_character_file(game, character)
    try:
        metadata = json.loads((dest / "metadata.json").read_text(encoding="utf-8"))
    except ValueError as exc:
        raise Rejected("metadata.json is not JSON") from exc
    if not isinstance(metadata, dict):
        raise Rejected("metadata.json is not an object")
    return character, metadata


def fetch_and_check(row: dict, dest: Path) -> dict:
    """Download a submission into dest and check it. Returns
    {"images": {stem: path}, "appearance": dict} or {..., "character": path,
    "metadata": dict}. Raises Rejected."""
    game, kind = row["game"], row["kind"]
    out: dict = {"images": {}}
    for path in submission_files(row["id"]):
        name = path.split("/", 1)[1]
        stem, _, ext = name.partition(".")
        data = download(path)
        if stem in FILE_STEMS:
            check_image(data, name)
            target = dest / name
            target.write_bytes(data)
            out["images"][stem] = target
        elif kind == "appearance" and name == "data.json":
            out["appearance"] = check_appearance(game, data)
        elif kind == "character" and name == "data.bin":
            out["character"], out["metadata"] = unpack_character(game, data, dest)
    if "face" not in out["images"] or "body" not in out["images"]:
        raise Rejected("face and body screenshots are required")
    if kind == "appearance" and "appearance" not in out:
        raise Rejected("data.json is missing")
    if kind == "character" and "character" not in out:
        raise Rejected("data.bin is missing")
    return out


# ---------------------------------------------------------------- issues ----
def fenced(text: str) -> str:
    """User text in a code block: no markdown, links or @mentions."""
    return "```text\n" + text.replace("```", "'''") + "\n```"


def plain_title(text: str) -> str:
    return re.sub(r"[\r\n@`]", " ", text)[:80]


def ensure_labels() -> None:
    have = {label["name"] for label in gh("GET", "labels?per_page=100")}
    wanted = {
        "dropbox": ("5319e7", "Submission from the in-app drop box"),
        "approved": ("0e8a16", "Publish this submission"),
        "declined": ("b60205", "Decline this submission"),
        "report": ("d93f0b", "Report about a published entry"),
    }
    for name, (color, description) in wanted.items():
        if name not in have:
            gh("POST", "labels", json={"name": name, "color": color, "description": description})


def summary_lines(row: dict, checked: dict) -> list[str]:
    shown_tags = (
        tags_with_body_type(row, checked["appearance"]) if "appearance" in checked else row["tags"]
    )
    lines = [
        f"Game: {GAME_NAMES[row['game']]}",
        f"Name: {row['name']}",
        f"Contributor: {row['contributor']}",
        f"Tags: {', '.join(shown_tags) or '-'}",
    ]
    meta = checked.get("metadata") or {}
    if meta:
        lines.append(
            f"Level {meta.get('level', '?')} {meta.get('class', '')}, "
            f"NG+{meta.get('ng_plus', 0)}, {meta.get('playtime', '')}"
        )
        stats = meta.get("stats")
        if isinstance(stats, dict):
            lines.append(", ".join(f"{k} {v}" for k, v in list(stats.items())[:12]))
        mods = meta.get("mods")
        if isinstance(mods, list) and mods:
            lines.append(f"Mods: {', '.join(str(m) for m in mods)}")
        mod = meta.get("mod_info") or meta.get("overhaul_mod")
        if isinstance(mod, dict) and mod.get("name"):
            lines.append(f"Mod: {mod.get('name')} {mod.get('version', '')}")
    lines += ["", row["description"] or "(no description)"]
    return lines


def open_review_issue(row: dict, checked: dict) -> int:
    images = []
    for stem in FILE_STEMS:
        path = checked["images"].get(stem)
        if path is not None:
            images.append((stem.title(), signed_url(f"{row['id']}/{path.name}")))
    table = (
        "| "
        + " | ".join(n for n, _ in images)
        + " |\n"
        + "|"
        + "---|" * len(images)
        + "\n"
        + "| "
        + " | ".join(f'<img src="{u}" width="260">' for _, u in images)
        + " |"
    )
    body = "\n\n".join(
        [
            f"<!-- dropbox:{row['id']} -->",
            f"**{GAME_NAMES[row['game']]} {row['kind']} submission**",
            fenced("\n".join(summary_lines(row, checked))),
            table,
            "Add the `approved` label to publish it, `declined` to delete it. "
            "Image links expire after 7 days.",
        ]
    )
    issue = gh(
        "POST",
        "issues",
        json={
            "title": f"[Drop Box] {row['game'].upper()}: {plain_title(row['name'])}",
            "body": body,
            "labels": ["dropbox"],
        },
    )
    return issue["number"]


# ---------------------------------------------------------------- intake ----
def intake() -> int:
    kind = os.environ["CONTENT_KIND"]
    ensure_labels()
    # "Z" form: a "+00:00" offset would reach PostgREST as a space
    cutoff = (datetime.now(UTC) - UNFINISHED_AFTER).strftime("%Y-%m-%dT%H:%M:%SZ")
    for row in rest(
        "GET",
        f"submissions?select=id&kind=eq.{kind}&status=eq.awaiting_files&created_at=lt.{cutoff}",
    ):
        delete_submission(row["id"])
        print(f"removed unfinished {row['id']}")

    for row in rest(
        "GET", f"submissions?select=*&kind=eq.{kind}&status=eq.pending&order=created_at"
    ):
        sid = row["id"]
        claimed = rest(
            "PATCH",
            f"submissions?id=eq.{sid}&status=eq.pending",
            json={"status": "in_review"},
            headers={"Prefer": "return=representation"},
        )
        if not claimed:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            try:
                checked = fetch_and_check(row, Path(tmp))
            except Rejected as exc:
                print(f"rejected {sid}: {exc}")
                delete_submission(sid)
                continue
            try:
                number = open_review_issue(row, checked)
            except Exception:
                rest("PATCH", f"submissions?id=eq.{sid}", json={"status": "pending"})
                raise
        print(f"opened issue #{number} for {sid}")

    for report in rest(
        "GET", f"reports?select=*&kind=eq.{kind}&resolved=eq.false&order=created_at"
    ):
        entry = entry_name(report["game"], report["entry_id"])
        gh(
            "POST",
            "issues",
            json={
                "title": f"[Report] {report['game'].upper()} {report['entry_id']}"
                + (f": {plain_title(entry)}" if entry else ""),
                "body": f"**{GAME_NAMES[report['game']]}** `{report['entry_id']}`\n\n"
                + fenced(report["reason"])
                + "\n\nClose this issue once it is handled.",
                "labels": ["report"],
            },
        )
        rest("PATCH", f"reports?id=eq.{report['id']}", json={"resolved": True})
        print(f"forwarded report {report['id']}")
    return 0


def game_dir(game: str) -> Path:
    return ROOT if game == "er" else ROOT / game


def load_index(game: str, key: str) -> dict:
    path = game_dir(game) / "index.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"version": "1.0", key: []}


def entry_name(game: str, entry_id: str) -> str:
    key = "presets" if os.environ["CONTENT_KIND"] == "appearance" else "characters"
    for entry in load_index(game, key).get(key, []):
        if entry.get("id") == entry_id:
            return str(entry.get("name", ""))
    return ""


# --------------------------------------------------------------- publish ----
def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def push_commit(message: str) -> None:
    git("config", "user.name", BOT)
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    git("add", "-A")
    git("commit", "-q", "-m", message)
    for attempt in range(5):
        try:
            git("push", "-q", "origin", "HEAD:main")
            return
        except subprocess.CalledProcessError:
            time.sleep(3 * (attempt + 1))
            git("pull", "-q", "--rebase", "origin", "main")
    raise RuntimeError("push to main failed")


def open_pr_preset_ids() -> set[int]:
    """Preset ids held by open ER submission PRs of the issue workflow."""
    ids = set()
    for pr in gh("GET", "pulls?state=open&per_page=100"):
        for f in gh("GET", f"pulls/{pr['number']}/files?per_page=100"):
            m = re.match(r"^presets/preset_(\d+)/", f["filename"])
            if m:
                ids.add(int(m.group(1)))
    return ids


def publish_preset(row: dict, checked: dict) -> str:
    import sanitize_images

    base = game_dir(row["game"])
    presets = base / "presets"
    used = {
        int(m.group(1))
        for p in presets.glob("preset_*")
        if (m := re.match(r"preset_(\d+)$", p.name))
    }
    used |= {
        int(m.group(1))
        for e in load_index(row["game"], "presets").get("presets", [])
        if (m := re.match(r"preset_(\d+)$", str(e.get("id", ""))))
    }
    if row["game"] == "er":
        used |= open_pr_preset_ids()
    preset_id = f"preset_{min(set(range(1000)) - used):03d}"
    folder = presets / preset_id
    folder.mkdir(parents=True)
    (folder / "data.json").write_text(
        json.dumps(
            {
                "id": preset_id,
                "name": row["name"],
                "author": row["contributor"],
                "tags": tags_with_body_type(row, checked["appearance"]),
                "description": row["description"],
                "appearance": checked["appearance"],
                "created": datetime.now(UTC).strftime("%Y-%m-%d"),
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    images = Path(tempfile.mkdtemp())
    for stem, path in checked["images"].items():
        (images / f"{stem}.jpg").write_bytes(path.read_bytes())
    sys.argv = ["sanitize_images.py", str(images), str(folder)]
    sanitize_images.main()
    import sync_index

    sync_index.main(base)
    return preset_id


def lock_name(row: dict) -> str:
    """Lock branch serializing publishes; ER characters share the issue flow's lock."""
    if row["kind"] == "character" and row["game"] == "er":
        return "id-assignment-lock"
    return "dropbox-publish-lock"


def acquire_lock(name: str) -> None:
    """Create branch name at main's head; only one run can. Waits up to 15 minutes."""
    main_sha = gh("GET", "git/ref/heads/main")["object"]["sha"]
    for _ in range(110):
        if gh("POST", "git/refs", json={"ref": f"refs/heads/{name}", "sha": main_sha}) is not None:
            return
        time.sleep(8)
    raise RuntimeError(f"lock branch {name} is still held; delete it if no publish is running")


def release_lock(name: str) -> None:
    try:
        gh("DELETE", f"git/refs/heads/{name}")
    except requests.HTTPError:
        pass


def publish_character(row: dict, checked: dict) -> str:
    import sanitize_submission

    game = row["game"]
    base = game_dir(game)
    used = {
        int(m.group(1))
        for p in (base / "characters").glob("character_*")
        if (m := re.match(r"character_(\d+)\.", p.name))
    }
    index = load_index(game, "characters")
    used |= {
        int(m.group(1))
        for e in index.get("characters", [])
        if (m := re.match(r"character_(\d+)$", str(e.get("id", ""))))
    }
    if game == "er":
        for ref in gh("GET", "git/matching-refs/heads/character-character_"):
            m = re.search(r"character-character_(\d+)$", ref["ref"])
            if m:
                used.add(int(m.group(1)))
    char_id = f"character_{max(used, default=-1) + 1:03d}"
    suffix = CHARACTER_SUFFIX[game]
    for sub in (
        "characters",
        "metadata",
        "screenshots/face",
        "screenshots/body",
        "screenshots/preview",
        "screenshots/thumbs",
    ):
        (base / sub).mkdir(parents=True, exist_ok=True)
    (base / "characters" / f"{char_id}{suffix}").write_bytes(checked["character"].read_bytes())

    meta = sanitize_submission.clean_metadata(checked["metadata"], game)
    for stem, path in checked["images"].items():
        sanitize_submission.reencode(path, base / "screenshots" / stem / f"{char_id}.jpg")
    with Image.open(base / "screenshots" / "face" / f"{char_id}.jpg") as face:
        face.thumbnail((400, 400))
        face.save(base / "screenshots" / "thumbs" / f"{char_id}.jpg", "JPEG", quality=85)

    if game == "er":
        url = f"https://raw.githubusercontent.com/{os.environ['GITHUB_REPOSITORY']}/main/"
    else:
        url = ""
    shots = {
        f"{stem}_url": f"{url}screenshots/{stem}/{char_id}.jpg"
        for stem in FILE_STEMS
        if stem in checked["images"]
    }
    shots["thumbnail_url"] = f"{url}screenshots/thumbs/{char_id}.jpg"
    meta.update(author=row["contributor"], submitted_by=row["contributor"], screenshots=shots)
    (base / "metadata" / f"{char_id}.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )

    entry = {
        "id": char_id,
        "name": row["name"],
        "author": row["contributor"],
        "description": row["description"],
        "tags": row["tags"],
        ("erc_url" if game == "er" else "file_url"): f"characters/{char_id}{suffix}",
        "metadata_url": f"{url}metadata/{char_id}.json",
        "screenshots": shots,
        "submitted_by": row["contributor"],
        "submitted_at": datetime.now(UTC).isoformat(),
        "downloads": 0,
        "likes": 0,
    }
    for key in (
        "level",
        "class",
        "body_type",
        "stats",
        "ng_plus",
        "playtime",
        "playtime_seconds",
        "has_dlc",
        "mods",
        "equipment",
        "requires_mod",
        "mod_info",
    ):
        if key in meta:
            entry[key] = meta[key]
    index.setdefault("characters", []).append(entry)
    index["characters"].sort(key=lambda c: c["id"])
    index["last_updated"] = datetime.now(UTC).isoformat()
    (base / "index.json").write_text(
        json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return char_id


def review_target(number: int) -> dict:
    """Submission row behind a drop-box issue the workflow itself opened."""
    issue = gh("GET", f"issues/{number}")
    m = MARKER.search(issue.get("body") or "")
    if issue["user"]["login"] != BOT or not m:
        raise SystemExit(f"#{number} is not a drop-box review issue")
    rows = rest("GET", f"submissions?select=*&id=eq.{m.group(1)}&status=eq.in_review")
    if not rows:
        raise SystemExit(f"#{number}: submission {m.group(1)} is gone or not in review")
    return rows[0]


def close_issue(number: int, comment: str, reason: str) -> None:
    gh("POST", f"issues/{number}/comments", json={"body": comment})
    gh("PATCH", f"issues/{number}", json={"state": "closed", "state_reason": reason})


def publish(number: int) -> int:
    row = review_target(number)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            checked = fetch_and_check(row, Path(tmp))
        except Rejected as exc:
            close_issue(number, f"Not published: {exc}", "not_planned")
            delete_submission(row["id"])
            return 1
        lock = lock_name(row)
        acquire_lock(lock)
        try:
            # Ids are picked from main as the previous publish left it
            git("fetch", "-q", "origin", "main")
            git("reset", "-q", "--hard", "origin/main")
            if row["kind"] == "appearance":
                new_id = publish_preset(row, checked)
            else:
                new_id = publish_character(row, checked)
            push_commit(f"feat: add {row['game']} {new_id} - {row['name'][:60]}")
        finally:
            release_lock(lock)
    delete_submission(row["id"])
    close_issue(number, f"Published as `{new_id}`.", "completed")
    return 0


def decline(number: int) -> int:
    row = review_target(number)
    delete_submission(row["id"])
    close_issue(number, "Declined; the submission was deleted.", "not_planned")
    return 0


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "intake":
        return intake()
    if command in ("publish", "decline") and len(sys.argv) > 2 and sys.argv[2].isdigit():
        return (publish if command == "publish" else decline)(int(sys.argv[2]))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
