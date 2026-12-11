"""管理界面一期测试：脱敏、数据解析、接口不含敏感字段。"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "admin"))
import app  # noqa: E402

OWNER = "o9cqFAKEOWNERIDFORTESTS0000@im.wechat"
TOKEN = "secret-bot-token-value"
CTX = "secret-context-token-value"


def make_fixture(tmp_path):
    data = tmp_path / "data"; data.mkdir()
    state = tmp_path / "state"; state.mkdir()
    (data / "owner.json").write_text(json.dumps(
        {"owner_id": OWNER, "owner_ids": [OWNER]}))
    (data / "session.json").write_text(json.dumps(
        {"bot_token": TOKEN, "login_at": time.time(), "cursor": "x"}))
    (data / "contacts.json").write_text(json.dumps(
        {OWNER: {"context_token": CTX}}))
    now = time.time()
    (data / "send_audit.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"ts": now, "direction": "send", "to": OWNER, "result": "ok",
         "attempt": 1, "elapsed_ms": 1200},
        {"ts": now, "direction": "send", "to": OWNER, "result": "no_echo",
         "attempt": 1},
        {"ts": now, "direction": "send", "to": OWNER, "result": "fail",
         "attempt": 2},
    ]))
    (state / "ilink-heartbeat").touch()
    log = tmp_path / "hook.jsonl"
    log.write_text(json.dumps({
        "started_at_ms": int(now * 1000), "outcome": "wake",
        "reason": "new_wechat_messages", "duration_ms": 3000,
        "stdout": f"leak {TOKEN}"}))
    return data, state, log


def test_mask_id():
    assert app.mask_id(OWNER) == "****RErY"
    assert app.mask_id("ab@x") == "****"
    assert app.mask_id("") == "—"
    assert app.mask_id(None) == "—"


def test_overview_no_secrets(tmp_path):
    data, state, log = make_fixture(tmp_path)
    ov = app.load_overview(data, state, log)
    blob = json.dumps(ov, ensure_ascii=False)
    assert TOKEN not in blob and CTX not in blob and OWNER not in blob
    assert ov["bridge"]["logged_in"] is True
    assert ov["binding"]["owner_count"] == 1
    assert ov["binding"]["owners_masked"] == ["****RErY"]
    assert ov["today"] == {"sent": 2, "failed": 1}
    assert [b["name"] for b in ov["backends"]] == ["Muse", "Hark", "Grok"]


def test_html_no_secrets(tmp_path):
    data, state, log = make_fixture(tmp_path)
    page = app.render_html(app.load_overview(data, state, log))
    assert TOKEN not in page and CTX not in page and OWNER not in page
    assert "管理界面" in page and "****RErY" in page


def test_missing_files_graceful(tmp_path):
    ov = app.load_overview(tmp_path / "nope", tmp_path / "nope2",
                           tmp_path / "nope.jsonl")
    assert ov["bridge"]["logged_in"] is False
    assert ov["today"] == {"sent": 0, "failed": 0}
    assert ov["recent_sends"] == [] and ov["hook_logs"] == []
