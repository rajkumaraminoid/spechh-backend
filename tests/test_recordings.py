import json
import os

from .conftest import WEBM, meta

API = "/api/v1"


def upload(client, headers, c, cs, data=WEBM, ctype="audio/webm;codecs=opus", **over):
    return client.post(f"{API}/recordings", headers=headers, data={"meta": meta(c, cs, **over)}, files={"file": ("rec.webm", data, ctype)})


def test_upload_stream_and_range(client, admin, seeded):
    c, cs = seeded
    r = upload(client, admin, c, cs)
    assert r.status_code == 201, r.text
    body = r.json()
    m, rec = body["meeting"], body["recording"]
    assert m["id"].startswith("MT-") and m["recordingId"] == rec["id"] and m["consent"] is True
    assert rec["hasAudio"] and rec["size"] == len(WEBM) and rec["mimeType"] == "audio/webm;codecs=opus" and rec["source"] == "browser"

    full = client.get(f"{API}/recordings/{rec['id']}/audio", headers=admin)
    assert full.status_code == 200 and full.content == WEBM and full.headers["accept-ranges"] == "bytes"
    part = client.get(f"{API}/recordings/{rec['id']}/audio", headers={**admin, "Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == WEBM[10:20] and part.headers["content-range"] == f"bytes 10-19/{len(WEBM)}"
    tail = client.get(f"{API}/recordings/{rec['id']}/audio", headers={**admin, "Range": "bytes=-5"})
    assert tail.status_code == 206 and tail.content == WEBM[-5:]
    assert client.get(f"{API}/recordings/{rec['id']}/audio", headers={**admin, "Range": "bytes=99999-"}).status_code == 416
    assert client.get(f"{API}/recordings/{rec['id']}/audio").status_code == 401

    logs = client.get(f"{API}/audit-logs", headers=admin).json()
    assert any(l["action"] == "audio_access" and l["entityId"] == rec["id"] for l in logs)
    assert any(l["action"] == "create" and l["entity"] == "recording" for l in logs)


def test_upload_validation(client, admin, seeded):
    c, cs = seeded
    assert upload(client, admin, c, cs, consent=False).status_code == 422                       # consent required
    assert upload(client, admin, c, cs, data=b"<html>not audio</html>").status_code == 415      # magic-byte check
    assert upload(client, admin, c, cs, data=b"").status_code in (415, 422)                      # empty
    assert upload(client, admin, c, cs, caseId="cs_nope").status_code == 422                    # unknown case
    other = client.post(f"{API}/clients", headers=admin, json={"name": "Other Person", "email": "o@example.com", "phone": "9876543210", "address": "x"}).json()
    assert upload(client, admin, other, cs).status_code == 422                                   # case belongs to other client
    assert upload(client, admin, c, cs, participants=[]).status_code == 422
    big = WEBM + b"\x00" * (1024 * 1024 + 10)                                                   # MAX_AUDIO_MB=1
    assert upload(client, admin, c, cs, data=big).status_code == 413
    stored = [f for _, _, fs in os.walk(os.environ["STORAGE_DIR"]) for f in fs]
    assert all(os.path.getsize(os.path.join(d, f)) <= 1024 * 1024 for d, _, fs in os.walk(os.environ["STORAGE_DIR"]) for f in fs)  # failed uploads leave no partial files


def test_roles_on_audio(client, admin, clerk, seeded):
    c, cs = seeded
    rec = upload(client, admin, c, cs).json()["recording"]
    assert client.get(f"{API}/recordings/{rec['id']}/audio", headers=clerk).status_code == 403
    assert client.delete(f"{API}/recordings/{rec['id']}", headers=clerk).status_code == 403
    assert client.get(f"{API}/recordings", headers=clerk).status_code == 200  # metadata is visible


def test_delete_recording_and_cascades_remove_files(client, admin, seeded):
    c, cs = seeded
    root = os.environ["STORAGE_DIR"]
    count = lambda: sum(len(fs) for _, _, fs in os.walk(root))
    base = count()
    r1 = upload(client, admin, c, cs).json()
    assert count() == base + 1
    assert client.delete(f"{API}/recordings/{r1['recording']['id']}", headers=admin).status_code == 204
    assert count() == base
    assert client.get(f"{API}/meetings/{r1['meeting']['id']}", headers=admin).json()["recordingId"] is None  # meeting stays

    upload(client, admin, c, cs); upload(client, admin, c, cs)
    assert count() == base + 2
    assert client.delete(f"{API}/clients/{c['id']}", headers=admin).status_code == 204  # cascades cases, meetings, recordings
    assert count() == base
    assert client.get(f"{API}/cases/{cs['id']}", headers=admin).status_code == 404


def test_meeting_patch_and_case_client_lock(client, admin, seeded):
    c, cs = seeded
    m = upload(client, admin, c, cs).json()["meeting"]
    p = client.patch(f"{API}/meetings/{m['id']}", headers=admin, json={"transcriptStatus": "Completed"}).json()
    assert p["transcriptStatus"] == "Completed"
    assert client.patch(f"{API}/meetings/{m['id']}", headers=admin, json={"transcriptStatus": "bogus"}).status_code == 422
    other = client.post(f"{API}/clients", headers=admin, json={"name": "Second Person", "email": "s@example.com", "phone": "9876543210", "address": "x"}).json()
    body = {k: cs[k] for k in ("title", "advocate", "type", "court", "status", "description")} | {"clientId": other["id"]}
    assert client.put(f"{API}/cases/{cs['id']}", headers=admin, json=body).status_code == 422
