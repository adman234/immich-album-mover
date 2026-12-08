"""End-to-end test of the album mover against a throwaway Immich.

Runs inside the tester container from compose.test.yml.
"""

from __future__ import annotations

import json
import os
import struct
import sys
import time
import urllib.request
import uuid
import zlib
from pathlib import Path

sys.path.insert(0, "/app")
import psycopg  # noqa: E402

import mover  # noqa: E402

BASE = os.environ["IMMICH_URL"] + "/api"
failures: list[str] = []


def call(method: str, path: str, body=None, token=None, key=None, raw=None, ctype=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if key:
        req.add_header("x-api-key", key)
    if data is not None:
        req.add_header("Content-Type", ctype or "application/json")
    with urllib.request.urlopen(req, timeout=60) as resp:
        out = resp.read()
    return json.loads(out) if out else None


def png(seed: int) -> bytes:
    """A tiny, unique PNG."""
    width = height = 8
    rows = b"".join(
        b"\x00"
        + bytes(
            v
            for x in range(width)
            for v in ((seed * 37 + x * 11 + y * 5) % 256, seed % 256, (x * y) % 256)
        )
        for y in range(height)
    )

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def upload(key: str, seed: int) -> str:
    boundary = uuid.uuid4().hex
    fields = {
        "deviceAssetId": f"test-{seed}",
        "deviceId": "test",
        "fileCreatedAt": "2026-01-01T00:00:00.000Z",
        "fileModifiedAt": "2026-01-01T00:00:00.000Z",
    }
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; filename="photo{seed}.png"\r\n'
        f"Content-Type: image/png\r\n\r\n".encode()
        + png(seed)
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    result = call("POST", "/assets", key=key, raw=b"".join(parts), ctype=f"multipart/form-data; boundary={boundary}")
    return result["id"]


def wait_for_server() -> None:
    for _ in range(180):
        try:
            if call("GET", "/server/ping")["res"] == "pong":
                return
        except Exception:
            pass
        time.sleep(2)
    sys.exit("Immich server did not come up")


def albums_of(conn, asset_id: str) -> set[str]:
    with conn.cursor() as cur:
        cur.execute(
            'SELECT al."albumName" FROM album_asset aa JOIN album al ON al.id = aa."albumId" '
            'WHERE aa."assetId" = %s',
            (asset_id,),
        )
        return {row[0] for row in cur.fetchall()}


def check(name: str, got, expected) -> None:
    status = "PASS" if got == expected else "FAIL"
    print(f"{status}  {name}: got {sorted(got) if isinstance(got, set) else got}, expected "
          f"{sorted(expected) if isinstance(expected, set) else expected}")
    if got != expected:
        failures.append(name)


def make_config(key: str, **overrides) -> mover.Config:
    config = mover.Config(
        immich_url=os.environ["IMMICH_URL"],
        api_key=key,
        db_host=os.environ["DB_HOSTNAME"],
        db_port=5432,
        db_user=os.environ["DB_USERNAME"],
        db_password=os.environ["DB_PASSWORD"],
        db_name=os.environ["DB_DATABASE_NAME"],
        dry_run=False,
        ignore_albums=["Best of"],
        state_file=Path("/tmp/state.json"),
    )
    for k, v in overrides.items():
        setattr(config, k, v)
    return config


def main() -> None:
    wait_for_server()
    call("POST", "/auth/admin-sign-up", {"email": "admin@test.local", "name": "Admin", "password": "test-admin-pw"})
    token = call("POST", "/auth/login", {"email": "admin@test.local", "password": "test-admin-pw"})["accessToken"]
    key = call("POST", "/api-keys", {"name": "mover", "permissions": ["all"]}, token=token)["secret"]
    other = call(
        "POST", "/admin/users", {"email": "friend@test.local", "name": "Friend", "password": "test-friend-pw"}, token=token
    )["id"]

    def album(name: str, shared: bool = False) -> str:
        body = {"albumName": name}
        if shared:
            body["albumUsers"] = [{"userId": other, "role": "editor"}]
        return call("POST", "/albums", body, key=key)["id"]

    ids = {name: album(name) for name in ["Camera", "Dogs", "Docs", "Best of"]}
    ids["Family (shared)"] = album("Family (shared)", shared=True)

    def add(album_name: str, asset_id: str) -> None:
        call("PUT", f"/albums/{ids[album_name]}/assets", {"ids": [asset_id]}, key=key)
        time.sleep(0.3)

    photos = {n: upload(key, n) for n in range(1, 8)}
    db = psycopg.connect(
        host=os.environ["DB_HOSTNAME"], user="postgres", password="testpass", dbname="immich", autocommit=True
    )

    # Your example: Camera -> Dogs -> Docs.
    add("Camera", photos[1]); add("Dogs", photos[1]); add("Docs", photos[1])
    # Ignored album never counts and is never changed.
    add("Camera", photos[2]); add("Best of", photos[2])
    add("Docs", photos[3]); add("Best of", photos[3]); add("Dogs", photos[3])
    # Shared albums are left alone.
    add("Camera", photos[4]); add("Family (shared)", photos[4])
    # Single album: nothing to do.
    add("Dogs", photos[5])

    # Dry run changes nothing.
    mover.Mover(make_config(key, dry_run=True)).run_once()
    check("dry run leaves photo 1 alone", albums_of(db, photos[1]), {"Camera", "Dogs", "Docs"})

    # Over the safety limit changes nothing.
    mover.Mover(make_config(key, max_removals=1)).run_once()
    check("over the limit leaves photo 1 alone", albums_of(db, photos[1]), {"Camera", "Dogs", "Docs"})

    m = mover.Mover(make_config(key))
    m.run_once()
    check("Camera -> Dogs -> Docs ends in Docs", albums_of(db, photos[1]), {"Docs"})
    check("ignored album alone with Camera", albums_of(db, photos[2]), {"Camera", "Best of"})
    check("ignored album kept, older album removed", albums_of(db, photos[3]), {"Dogs", "Best of"})
    check("shared album untouched", albums_of(db, photos[4]), {"Camera", "Family (shared)"})
    check("single album untouched", albums_of(db, photos[5]), {"Dogs"})

    # Moving back: Camera -> Dogs -> Docs -> Dogs ends in Dogs.
    add("Dogs", photos[1])
    m.run_once()
    check("moving back to Dogs ends in Dogs", albums_of(db, photos[1]), {"Dogs"})

    # Copy on the phone: the app keeps re-adding both albums.
    add("Camera", photos[6]); add("Docs", photos[6])
    m.run_once()
    check("copy: first pass removes Camera", albums_of(db, photos[6]), {"Docs"})
    add("Camera", photos[6])  # app re-adds the copy still in Camera
    m.run_once()
    check("copy: second pass removes Docs", albums_of(db, photos[6]), {"Camera"})
    add("Docs", photos[6])  # app re-adds the copy in Docs
    m.run_once()
    check("copy: bouncing photo is left in both", albums_of(db, photos[6]), {"Camera", "Docs"})
    m.run_once()
    check("copy: stays in both on later runs", albums_of(db, photos[6]), {"Camera", "Docs"})

    # State survives a restart.
    m2 = mover.Mover(make_config(key))
    m2.run_once()
    check("bounce memory survives restart", albums_of(db, photos[6]), {"Camera", "Docs"})

    # ONLY_ALBUMS limits which albums are managed.
    add("Camera", photos[7]); add("Dogs", photos[7]); add("Docs", photos[7])
    mover.Mover(make_config(key, only_albums=["Dogs", "Docs"], state_file=Path("/tmp/state2.json"))).run_once()
    check("only Dogs/Docs managed, Camera kept", albums_of(db, photos[7]), {"Camera", "Docs"})

    # The mover's database connection cannot write.
    conn = m._connect()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE album SET description = 'x'")
        check("database connection is read-only", "wrote", "refused")
    except psycopg.errors.ReadOnlySqlTransaction:
        check("database connection is read-only", "refused", "refused")

    print()
    print("ALL PASSED" if not failures else f"{len(failures)} FAILED: {failures}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
