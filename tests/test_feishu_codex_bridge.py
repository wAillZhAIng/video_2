"""Regression tests for the standalone Feishu bridge's Codex CLI adapter."""
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import feishu_local_bridge as bridge


@pytest.mark.parametrize("resume", [False, True])
def test_script_turn_uses_account_defaults_and_attached_images(tmp_path: Path, resume):
    target = tmp_path / "scripts.json"
    target.write_text('{"scripts":["old"]}', encoding="utf-8")
    images = [tmp_path / "图 1.png", tmp_path / "图2.png"]
    reply = json.dumps({"scripts": [{"text": "A"}, "B"]})
    events = [
        {"type": "thread.started", "thread_id": "batch"},
        {"type": "item.completed", "item": {"type": "error", "message": "skills budget"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": reply}},
    ]
    result = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")
    with patch.object(bridge, "find_codex_exe", return_value="codex"), patch.object(
        bridge.subprocess, "run", return_value=result
    ) as run:
        _, scripts, tid = bridge.run_codex_engine(
            "design", tmp_path, target, ["脚本1", "脚本2"],
            thread_id="batch" if resume else None, image_paths=images,
        )
    args = run.call_args.args[0]
    assert args[1:4] == ["exec", "--sandbox", "read-only"]
    assert ("resume" in args) is resume
    assert "--ignore-user-config" in args and "--model" not in args
    assert "--dangerously-bypass-approvals-and-sandbox" not in args
    assert [args[i + 1] for i, arg in enumerate(args) if arg == "-i"] == [str(p.resolve()) for p in images]
    assert args[-1] == "-" and run.call_args.kwargs["input"] == "design"
    if resume:
        assert args[-2] == "batch"
    assert tid == "batch"
    assert [s["text"] for s in scripts] == ["A", "B"]
    assert json.loads(target.read_text(encoding="utf-8"))["scripts"] == scripts


@pytest.mark.parametrize("entries", [[], ["A"], ["A", " "], ["A", " A"], ["A", "B", "C"], [1, "B"]])
def test_bad_turn_preserves_previous_scripts(tmp_path: Path, entries):
    target = tmp_path / "scripts.json"
    target.write_text("original")
    reply = json.dumps({"scripts": entries})
    event = {"type": "item.completed", "item": {"type": "agent_message", "text": reply}}
    result = subprocess.CompletedProcess([], 0, json.dumps(event), "")
    with patch.object(bridge, "find_codex_exe", return_value="codex"), patch.object(
        bridge.subprocess, "run", return_value=result
    ), pytest.raises(RuntimeError):
        bridge.run_codex_engine("design", tmp_path, target, ["a", "b"])
    assert target.read_text() == "original"


def test_preserve_only_role_labels_in_cached_photo_names():
    cached = Path("ref_img_02.png")
    assert bridge._image_role_filename(cached, "private_掌心比例.jpg") == "ref_img_02_掌心比例.png"
    assert bridge._image_role_filename(cached, "plain.jpg") == cached.name


def test_qa_frame_orders_use_real_shot_durations():
    with patch.object(bridge.httpx, "Client") as client:
        response = client.return_value.__enter__.return_value.get.return_value
        response.raise_for_status.return_value.json.side_effect = [
            {"batches": [{"items": [{"id": "item", "project_id": "project"}]}]},
            [{"order": n, "duration_seconds": seconds} for n, seconds in enumerate([3,3,5,3,4], 1)],
        ] * 2
        assert bridge._qa_timeline("item", 18) == [1,1,2,2,3,3,3,4,4,5,5,5]
        assert bridge._qa_timeline("item", 7) == []


def test_failed_turn_reports_model_error_without_overwriting(tmp_path: Path):
    target = tmp_path / "scripts.json"
    target.write_text("original")
    event = {"type": "turn.failed", "error": {"message": "model is not supported"}}
    result = subprocess.CompletedProcess([], 1, json.dumps(event), "skills budget exceeded")
    with patch.object(bridge, "find_codex_exe", return_value="codex"), patch.object(
        bridge.subprocess, "run", return_value=result
    ), pytest.raises(RuntimeError, match="model is not supported"):
        bridge.run_codex_engine("design", tmp_path, target, ["a"])
    assert target.read_text() == "original"
