"""Local Windows Bridge Daemon for vast.ai video_2 <-> Feishu Bitable (Antigravity / Codex product-image storyboard design).

Responsibilities:
1. Maintains an SSH tunnel to vast.ai video_2 (127.0.0.1:18767) if not already reachable.
2. Sends periodic heartbeats to video_2 so the web UI shows live bridge status.
3. Claims '一键同步飞书' jobs:
   - Reads Feishu Bitable records & ensures script columns ('脚本1'..'脚本N') exist from col 5+.
   - Downloads reference videos & reference images locally to E:\\feishu_sync\\<product>_<record_id>\\.
   - Uploads downloaded media to vast.ai video_2 (ReferenceVideo + Product library).
   - Invokes user-selected local engine (Antigravity or Codex) to design storyboards from product images
     to generate N distinct scripts according to the configured prompt requirements.
   - Writes '脚本1'..'脚本N' back to Feishu Bitable and reports completion to video_2.
4. Claims finished '一键生成视频' batches (once ALL items finish):
   - Auto-downloads all generated videos to E:\\vast视频\\.
   - Auto-archives every video into product-named folders E:\\vast视频\\<产品名称>\\<任务名称>_脚本k.mp4.
"""
from __future__ import annotations

import base64
import json
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

def _default_sync_dir() -> Path:
    if os.getenv("FEISHU_LOCAL_SYNC_DIR"):
        return Path(os.getenv("FEISHU_LOCAL_SYNC_DIR", ""))
    if sys.platform == "win32" and Path("E:\\").exists():
        return Path(r"E:\feishu_sync")
    return Path.home() / "Downloads" / "feishu_sync"


def _default_archive_dir() -> Path:
    if os.getenv("FEISHU_LOCAL_ARCHIVE_DIR"):
        return Path(os.getenv("FEISHU_LOCAL_ARCHIVE_DIR", ""))
    if sys.platform == "win32" and Path("E:\\").exists():
        return Path(r"E:\vast视频")
    return Path.home() / "Downloads" / "vast"


def _default_video2_api_url() -> str:
    env_url = os.getenv("VIDEO2_API_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    for candidate in ("http://127.0.0.1:8080", "http://127.0.0.1:18767"):
        try:
            if httpx.get(f"{candidate}/api/health", timeout=1.5, trust_env=False).status_code == 200:
                return candidate
        except Exception:
            pass
    return "http://127.0.0.1:8080" if sys.platform != "win32" else "http://127.0.0.1:18767"


# --- Configuration ---
SYNC_DIR_DEFAULT = _default_sync_dir()
ARCHIVE_DIR_DEFAULT = _default_archive_dir()
VIDEO2_API_URL = _default_video2_api_url()
SSH_HOST = os.getenv("VAST_SSH_HOST", "root@220.135.0.171")
SSH_PORT = os.getenv("VAST_SSH_PORT", "59748")
SSH_LOCAL_PORT = int(os.getenv("VAST_LOCAL_PORT", "18767"))
SSH_REMOTE_PORT = int(os.getenv("VAST_REMOTE_PORT", "18767"))
ENDPOINT_FILE = SYNC_DIR_DEFAULT / ".antigravity_endpoint.json"
CONFIG_FILE = SYNC_DIR_DEFAULT / "bridge_config.json"
TUNNEL_TARGET_FILE = SYNC_DIR_DEFAULT / "tunnel_target.json"
VLM_QA_CONFIG_FILE = SYNC_DIR_DEFAULT / "vlm_qa_config.json"
WORK_STATE_DIR = SYNC_DIR_DEFAULT / "work"
MAX_SHOT_SECONDS_HARD = 8.0
TARGET_SUBSHOT_SECONDS = 5.0
VLM_QA_TIMEOUT_SECONDS = 45.0

CODEX_CANDIDATES = [
    os.getenv("CODEX_BIN", ""),
    shutil.which("codex") or "",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/opt/homebrew/bin/codex",
    "/usr/local/bin/codex",
    r"C:\Users\MSI\.codex\.sandbox-bin\codex.exe",
    r"C:\Users\MSI\.codex\plugins\.plugin-appserver\codex.exe",
]
FFMPEG_DIRS = [
    "/opt/homebrew/bin",
    "/usr/local/bin",
    r"D:\codex项目\guoshen_desktop\assets\bin",
    r"D:\Cache\Temp\jellyfish-rea-bin",
    r"E:\ComfyUI",
]
VENV_SCRIPTS = SYNC_DIR_DEFAULT / ".venv" / "Scripts"


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def build_tool_env() -> dict[str, str]:
    env = dict(os.environ)
    extra = [str(VENV_SCRIPTS)]
    fallback_venv = Path(r"E:\feishu_sync\.venv\Scripts")
    if fallback_venv.is_dir() and str(fallback_venv) not in extra:
        extra.append(str(fallback_venv))
    extra += [d for d in FFMPEG_DIRS if Path(d).is_dir()]
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["PYTHONUTF8"] = "1"
    return env


def _find_tool(name: str) -> str | None:
    env = build_tool_env()
    return shutil.which(name, path=env.get("PATH", ""))


def find_rea_video_exe() -> str | None:
    for cand in (
        VENV_SCRIPTS / "rea-video.exe",
        VENV_SCRIPTS / "rea-video",
        SYNC_DIR_DEFAULT / ".venv" / "bin" / "rea-video",
        Path(r"E:\feishu_sync\.venv\Scripts\rea-video.exe"),
        Path(sys.executable).parent / "rea-video.exe",
        Path(sys.executable).parent / "rea-video",
    ):
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return shutil.which("rea-video")


def find_codex_exe() -> str | None:
    for cand in CODEX_CANDIDATES:
        if cand and Path(cand).is_file():
            return str(Path(cand))
    return None



def _probe_antigravity_endpoint(addr: str, csrf: str, *, timeout: float = 2.5) -> bool:
    if not addr or not csrf:
        return False
    try:
        r = httpx.post(
            f"http://{addr}/product.v1.ConversationService/ListConversations",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            json={"pageSize": 1},
            timeout=timeout,
        )
        return r.status_code == 200
    except Exception:
        return False


def _discover_antigravity_daemon_endpoints() -> list[tuple[str, str]]:
    """Auto-discover live Antigravity language server port & CSRF token from ~/.gemini/antigravity/daemon/hub_*.json."""
    daemon_dir = Path.home() / ".gemini" / "antigravity" / "daemon"
    if not daemon_dir.is_dir():
        return []
    hub_files = sorted(
        daemon_dir.glob("hub_*.json"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    candidates: list[tuple[str, str]] = []
    for hf in hub_files[:8]:
        try:
            data = json.loads(hf.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                continue
            port = data.get("httpPort") or data.get("port")
            csrf = str(data.get("csrfToken") or data.get("csrf_token") or "").strip()
            if port and csrf:
                candidates.append((f"localhost:{int(port)}", csrf))
        except Exception:
            continue
    return candidates


def load_antigravity_endpoint(*, verify: bool = True) -> tuple[str, str]:
    candidates: list[tuple[str, str, bool]] = []
    env_addr = os.getenv("ANTIGRAVITY_LS_ADDRESS", "").strip()
    env_csrf = os.getenv("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if env_addr and env_csrf:
        candidates.append((env_addr, env_csrf, False))

    cached_addr, cached_csrf = "", ""
    if ENDPOINT_FILE.is_file():
        try:
            data = json.loads(ENDPOINT_FILE.read_text(encoding="utf-8-sig"))
            cached_addr = str(data.get("address") or "").strip()
            cached_csrf = str(data.get("csrf_token") or "").strip()
            if cached_addr and cached_csrf:
                candidates.append((cached_addr, cached_csrf, False))
        except Exception:
            pass

    for d_addr, d_csrf in _discover_antigravity_daemon_endpoints():
        if (d_addr, d_csrf) != (cached_addr, cached_csrf):
            candidates.append((d_addr, d_csrf, True))

    if not verify:
        return (candidates[0][0], candidates[0][1]) if candidates else ("", "")

    for addr, csrf, should_cache in candidates:
        if _probe_antigravity_endpoint(addr, csrf):
            if should_cache or (addr, csrf) != (cached_addr, cached_csrf):
                try:
                    ENDPOINT_FILE.parent.mkdir(parents=True, exist_ok=True)
                    ENDPOINT_FILE.write_text(
                        json.dumps({"address": addr, "csrf_token": csrf}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    log(f"Auto-discovered live Antigravity endpoint: http://{addr}")
                except Exception:
                    pass
            return addr, csrf
    return "", ""


def check_antigravity_reachable() -> bool:
    addr, csrf = load_antigravity_endpoint(verify=True)
    return bool(addr and csrf)


def check_gemini_web_ready() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except Exception:
        return False


def safe_name(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (value or "").strip()).strip(". ")
    return cleaned[:100] or fallback


def extract_cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                txt = item.get("text") or item.get("name") or ""
                if txt:
                    parts.append(str(txt))
            elif item is not None:
                parts.append(str(item))
        return "".join(parts).strip()
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "").strip()
    return str(value).strip()


def extract_attachments(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        {
            "file_token": str(item["file_token"]),
            "name": str(item.get("name") or f"{item['file_token']}.bin"),
            "size": int(item.get("size") or 0),
        }
        for item in value
        if isinstance(item, dict) and item.get("file_token")
    ]


def script_column_names(start_column: str, count: int) -> list[str]:
    base = (start_column or "脚本1").strip()
    m = re.match(r"^(.*?)(\d+)$", base)
    if m:
        prefix = m.group(1) or "脚本"
        start_num = max(1, int(m.group(2)))
    else:
        prefix = base or "脚本"
        start_num = 1
    return [f"{prefix}{start_num + i}" for i in range(max(1, min(int(count or 5), 20)))]


def resolve_columns(fields: list[dict[str, Any]], cfg: dict[str, Any]) -> dict[str, str]:
    names = [str(f.get("field_name") or "").strip() for f in fields if f.get("field_name")]
    name_set = set(names)
    text_names = [str(f.get("field_name") or "").strip() for f in fields if f.get("field_name") and f.get("type") != 17]
    att_names = [str(f.get("field_name") or "").strip() for f in fields if f.get("field_name") and f.get("type") == 17]

    def _pick(key: str, default_name: str, pool: list[str], fallback_idx: int, hints: tuple[str, ...]) -> str:
        c = str(cfg.get(key) or default_name).strip()
        if c and c in name_set and (not pool or c in pool):
            return c
        for n in (pool or names):
            if any(h in n for h in hints):
                return n
        if 0 <= fallback_idx < len(pool):
            return pool[fallback_idx]
        return ""

    return {
        "col_product_name": _pick("col_product_name", "产品名称", text_names, 0, ("产品名称", "产品", "商品")),
        "col_reference_video": _pick("col_reference_video", "参考视频", att_names or names, 0, ("参考视频", "视频")),
        "col_reference_image": _pick("col_reference_image", "参考图", att_names or names, 1, ("参考图", "图片", "产品图")),
        "col_task_name": _pick("col_task_name", "任务名称", text_names, -1, ("任务名称", "任务", "标题")),
        "col_script_start": str(cfg.get("col_script_start") or "脚本1").strip(),
    }


def load_tunnel_target() -> tuple[str, str, int, int]:
    """Load SSH host/port dynamically from tunnel_target.json so Vast restarts only update 1 JSON."""
    host, port, lport, rport = SSH_HOST, str(SSH_PORT), SSH_LOCAL_PORT, SSH_REMOTE_PORT
    if TUNNEL_TARGET_FILE.is_file():
        try:
            data = json.loads(TUNNEL_TARGET_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                host = str(data.get("ssh_host") or host).strip()
                port = str(data.get("ssh_port") or port).strip()
                lport = int(data.get("local_port") or lport)
                rport = int(data.get("remote_port") or rport)
        except Exception:
            pass
    return host, port, lport, rport


class SSHTunnel:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None

    def ensure(self) -> bool:
        try:
            r = httpx.get(f"{VIDEO2_API_URL}/api/health", timeout=3.0, trust_env=False)
            if r.status_code == 200:
                return True
        except Exception:
            pass
        if os.getenv("FEISHU_BRIDGE_NO_SSH", "").lower() in {"1", "true", "yes"}:
            return False
        if VIDEO2_API_URL.endswith(":8080") and not TUNNEL_TARGET_FILE.is_file():
            return False
        if self.proc and self.proc.poll() is None:
            time.sleep(1.0)
            return False
        if not VIDEO2_API_URL.startswith(("http://127.0.0.1:", "http://localhost:")):
            return False
        host, port, lport, rport = load_tunnel_target()
        log(f"Starting SSH tunnel to {host}:{port} (localhost:{lport} -> 127.0.0.1:{rport})")
        cmd = [
            "ssh",
            "-N",
            "-L", f"{lport}:127.0.0.1:{rport}",
            "-p", str(port),
            "-o", "BatchMode=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "ExitOnForwardFailure=yes",
            host,
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(15):
            time.sleep(0.5)
            try:
                if httpx.get(f"{VIDEO2_API_URL}/api/health", timeout=2.0).status_code == 200:
                    log("SSH tunnel connected to video_2.")
                    return True
            except Exception:
                pass
        return False


def feishu_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def feishu_list_fields(api_base: str, token: str, app_token: str, table_id: str, view_id: str) -> list[dict[str, Any]]:
    url = f"{api_base}/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    with httpx.Client(timeout=30.0) as client:
        while True:
            params: dict[str, Any] = {"page_size": 100}
            if view_id:
                params["view_id"] = view_id
            if page_token:
                params["page_token"] = page_token
            r = client.get(url, headers=feishu_headers(token), params=params)
            data = r.json()
            if r.status_code != 200 or data.get("code") != 0:
                raise RuntimeError(f"Feishu list_fields failed: {data}")
            d = data.get("data") or {}
            items.extend(d.get("items") or [])
            if not d.get("has_more"):
                break
            page_token = d.get("page_token")
    return items


def feishu_ensure_script_columns(api_base: str, token: str, app_token: str, table_id: str, view_id: str, start_col: str, count: int) -> list[str]:
    fields = feishu_list_fields(api_base, token, app_token, table_id, view_id)
    existing = {str(f.get("field_name") or "").strip() for f in fields}
    desired = script_column_names(start_col, count)
    url = f"{api_base}/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    with httpx.Client(timeout=30.0) as client:
        for col in desired:
            if col not in existing:
                log(f"Creating missing Feishu script column: {col}")
                r = client.post(url, headers=feishu_headers(token), json={"field_name": col, "type": 1})
                data = r.json()
                if r.status_code != 200 or data.get("code") != 0:
                    raise RuntimeError(f"Failed creating Feishu column {col}: {data}")
                existing.add(col)
    return desired


def feishu_list_records(api_base: str, token: str, app_token: str, table_id: str, view_id: str) -> list[dict[str, Any]]:
    url = f"{api_base}/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records"
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    with httpx.Client(timeout=30.0) as client:
        while True:
            params: dict[str, Any] = {"page_size": 100}
            if view_id:
                params["view_id"] = view_id
            if page_token:
                params["page_token"] = page_token
            r = client.get(url, headers=feishu_headers(token), params=params)
            data = r.json()
            if r.status_code != 200 or data.get("code") != 0:
                raise RuntimeError(f"Feishu list_records failed: {data}")
            d = data.get("data") or {}
            items.extend(d.get("items") or [])
            if not d.get("has_more"):
                break
            page_token = d.get("page_token")
    return items


def feishu_download_media(api_base: str, token: str, file_token: str, dest: Path, expected_size: int = 0) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and expected_size > 0 and dest.stat().st_size == expected_size:
        return dest
    url = f"{api_base}/open-apis/drive/v1/medias/{file_token}/download"
    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        with client.stream("GET", url, headers=feishu_headers(token)) as resp:
            if resp.status_code != 200:
                raise RuntimeError(f"Feishu media download {file_token} failed: HTTP {resp.status_code}")
            with dest.open("wb") as fh:
                for chunk in resp.iter_bytes(65536):
                    fh.write(chunk)
    return dest


def feishu_update_record(api_base: str, token: str, app_token: str, table_id: str, record_id: str, fields: dict[str, Any]) -> None:
    url = f"{api_base}/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}"
    with httpx.Client(timeout=30.0) as client:
        r = client.put(url, headers=feishu_headers(token), json={"fields": fields})
        data = r.json()
        if r.status_code != 200 or data.get("code") != 0:
            raise RuntimeError(f"Feishu update record {record_id} failed: {data}")


def _fmt_tc(seconds: float) -> str:
    s = max(0.0, float(seconds))
    mins = int(s // 60)
    rem = s - mins * 60
    return f"{mins:02d}:{rem:04.1f}"


def _builtin_ffmpeg_decompose(video_path: Path, out_dir: Path) -> Path:
    """Cross-platform built-in FFmpeg scene-cut decomposer when rea-video binary is absent."""
    ffmpeg_exe = _find_tool("ffmpeg")
    ffprobe_exe = _find_tool("ffprobe")
    if not ffmpeg_exe or not ffprobe_exe:
        raise RuntimeError("未找到 rea-video 且本机缺少 ffmpeg/ffprobe，请安装 ffmpeg（macOS: brew install ffmpeg）")

    env = build_tool_env()
    probe_proc = subprocess.run(
        [ffprobe_exe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(video_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if probe_proc.returncode != 0:
        raise RuntimeError(f"ffprobe 读取参考视频失败 ({video_path.name}): {probe_proc.stderr[-400:]}")
    probe_data = json.loads(probe_proc.stdout or "{}")
    vstream = next((s for s in probe_data.get("streams", []) if s.get("codec_type") == "video"), {})
    duration = float((probe_data.get("format") or {}).get("duration") or vstream.get("duration") or 0.0)
    if duration <= 0.0:
        duration = 12.0
    width = int(vstream.get("width") or 0)
    height = int(vstream.get("height") or 0)
    fps = str(vstream.get("r_frame_rate") or "unknown")

    scene_proc = subprocess.run(
        [ffmpeg_exe, "-hide_banner", "-i", str(video_path), "-vf", "select='gt(scene,0.28)',showinfo", "-f", "null", "-"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    cuts: list[float] = []
    for match in re.finditer(r"pts_time:(\d+(?:\.\d+)?)", scene_proc.stderr or ""):
        t = float(match.group(1))
        if 0.8 <= t <= duration - 0.8 and (not cuts or t - cuts[-1] >= 0.8):
            cuts.append(round(t, 3))

    if not cuts and duration > 4.0:
        step = max(3.0, duration / max(2, min(6, int(round(duration / 3.5)))))
        t = step
        while t < duration - 0.8:
            cuts.append(round(t, 3))
            t += step

    bounds = [0.0] + cuts + [round(duration, 3)]
    shots_dir = out_dir / "shots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    shots: list[dict[str, Any]] = []
    for idx in range(len(bounds) - 1):
        start_t = bounds[idx]
        end_t = bounds[idx + 1]
        mid_t = round((start_t + end_t) / 2.0, 3)
        shot_name = f"shot_{idx + 1:03d}.jpg"
        shot_path = shots_dir / shot_name
        subprocess.run(
            [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{mid_t:.3f}", "-i", str(video_path), "-frames:v", "1", "-q:v", "2", str(shot_path)],
            env=env,
            capture_output=True,
            timeout=60,
        )
        shots.append({
            "shot_index": idx + 1,
            "start": start_t,
            "end": end_t,
            "duration": round(end_t - start_t, 3),
            "timecode": f"{_fmt_tc(start_t)}-{_fmt_tc(end_t)}",
            "keyframe": f"shots/{shot_name}" if shot_path.is_file() else "",
        })

    cols = 3
    rows = max(1, math.ceil(len(shots) / cols))
    storyboard_path = out_dir / "storyboard.jpg"
    if any((shots_dir / f"shot_{s['shot_index']:03d}.jpg").is_file() for s in shots):
        subprocess.run(
            [
                ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(shots_dir / "shot_%03d.jpg"),
                "-vf", f"scale=360:-2,tile={cols}x{rows}",
                "-frames:v", "1", "-q:v", "2", str(storyboard_path),
            ],
            env=env,
            capture_output=True,
            timeout=60,
        )

    md_lines = [
        f"# Video Breakdown: {video_path.name}",
        "",
        f"- Duration: `{duration:.2f}s`",
        f"- Resolution: `{width}x{height}` | FPS: `{fps}`",
        f"- Shots: `{len(shots)}`",
        f"- Decomposer: `builtin-ffmpeg`",
        "",
        "| Shot | Timecode | Duration | Keyframe |",
        "| --- | --- | --- | --- |",
    ]
    for s in shots:
        md_lines.append(f"| {s['shot_index']} | `{s['timecode']}` | {s['duration']:.2f}s | `{s['keyframe']}` |")
    (out_dir / "VIDEO.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    breakdown = {
        "video": video_path.name,
        "duration": round(duration, 3),
        "width": width,
        "height": height,
        "fps": fps,
        "decomposer": "builtin-ffmpeg",
        "shots": shots,
    }
    (out_dir / "breakdown.json").write_text(json.dumps(breakdown, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"Built-in FFmpeg decompose finished: {video_path.name} -> {len(shots)} shots")
    return out_dir


_WHISPER_MODEL: Any = None


def _transcribe_reference_audio(video_path: Path, out_dir: Path) -> dict[str, Any]:
    """Extract reference video speech with faster-whisper (if available) or whisper CLI."""
    global _WHISPER_MODEL
    transcript_path = out_dir / "transcript.json"
    if transcript_path.is_file():
        try:
            return json.loads(transcript_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    ffmpeg_exe = _find_tool("ffmpeg")
    if not ffmpeg_exe:
        return {"language": "", "segments": []}
    env = build_tool_env()
    wav_path = out_dir / "audio.wav"
    subprocess.run(
        [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path)],
        env=env,
        capture_output=True,
        timeout=120,
    )
    if not wav_path.is_file() or wav_path.stat().st_size < 1024:
        return {"language": "", "segments": []}

    segments_out: list[dict[str, Any]] = []
    language = ""
    try:
        import wave
        import numpy as np  # type: ignore
        from faster_whisper import WhisperModel  # type: ignore

        with wave.open(str(wav_path), "rb") as wf:
            pcm = wf.readframes(wf.getnframes())
        audio_np = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if _WHISPER_MODEL is None:
            _WHISPER_MODEL = WhisperModel("base", device="cpu", compute_type="int8")
        segs, info = _WHISPER_MODEL.transcribe(audio_np, vad_filter=True)
        language = str(getattr(info, "language", "") or "")
        for seg in segs:
            txt = (getattr(seg, "text", "") or "").strip()
            if txt:
                st = round(float(seg.start), 2)
                ed = round(float(seg.end), 2)
                segments_out.append({
                    "start": st,
                    "end": ed,
                    "timecode": f"{_fmt_tc(st)}-{_fmt_tc(ed)}",
                    "text": txt,
                })
    except ImportError:
        whisper_exe = _find_tool("whisper")
        if whisper_exe:
            subprocess.run(
                [whisper_exe, str(wav_path), "--model", "base", "--output_format", "json", "--output_dir", str(out_dir)],
                env=env,
                capture_output=True,
                timeout=300,
            )
            w_json = out_dir / "audio.json"
            if w_json.is_file():
                try:
                    w_data = json.loads(w_json.read_text(encoding="utf-8"))
                    language = str(w_data.get("language") or "")
                    for seg in w_data.get("segments") or []:
                        txt = str(seg.get("text") or "").strip()
                        if txt:
                            st = round(float(seg.get("start") or 0.0), 2)
                            ed = round(float(seg.get("end") or 0.0), 2)
                            segments_out.append({
                                "start": st,
                                "end": ed,
                                "timecode": f"{_fmt_tc(st)}-{_fmt_tc(ed)}",
                                "text": txt,
                            })
                except Exception:
                    pass
    except Exception as exc:
        log(f"ASR transcription warning for {video_path.name}: {exc}")
    finally:
        try:
            wav_path.unlink(missing_ok=True)
        except Exception:
            pass

    result = {"language": language, "segments": segments_out}
    transcript_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if segments_out:
        log(f"ASR extracted {len(segments_out)} narration segment(s) ({language or 'auto'}) for {video_path.name}")
    return result


def _append_asr_to_video_md(video_md_path: Path, transcript: dict[str, Any]) -> None:
    segments = transcript.get("segments") or []
    if not segments or not video_md_path.is_file():
        return
    existing = video_md_path.read_text(encoding="utf-8")
    if "## 原片旁白 / 语音识别 (ASR)" in existing:
        return
    lines = ["", "## 原片旁白 / 语音识别 (ASR)", f"- Detected Language: `{transcript.get('language') or 'auto'}`", ""]
    for seg in segments:
        lines.append(f"- `{seg['timecode']}`: {seg['text']}")
    video_md_path.write_text(existing.rstrip() + "\n" + "\n".join(lines) + "\n", encoding="utf-8")


def run_rea_video_decompose(video_path: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    rea_exe = find_rea_video_exe()
    if not rea_exe:
        log(f"rea-video not found; using built-in FFmpeg decomposer for {video_path.name}")
        _builtin_ffmpeg_decompose(video_path, out_dir)
        transcript = _transcribe_reference_audio(video_path, out_dir)
        _append_asr_to_video_md(out_dir / "VIDEO.md", transcript)
        return out_dir
    env = build_tool_env()
    cmd = [rea_exe, "decompose", str(video_path), "-o", str(out_dir)]
    log(f"Running rea-video decompose: {' '.join(cmd)}")
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    if proc.returncode != 0 or not (out_dir / "breakdown.json").is_file():
        err_tail = (proc.stderr or proc.stdout or "")[-600:]
        log(f"rea-video decompose stderr: {err_tail}")
        raise RuntimeError(f"rea-video 预拆解参考视频失败 ({video_path.name}): {err_tail}")
    transcript = _transcribe_reference_audio(video_path, out_dir)
    _append_asr_to_video_md(out_dir / "VIDEO.md", transcript)
    return out_dir


def build_agent_prompt_replicate(
    *,
    video_path: Path | None,
    image_paths: list[Path],
    rea_out_dir: Path | None,
    output_json_path: Path,
    product_name: str,
    task_name: str,
    analysis_prompt: str,
    script_count: int,
    script_cols: list[str],
    engine: str = "codex",
) -> str:
    imgs_text = "\n".join(f"- {p}" for p in image_paths) if image_paths else "- (无参考图)"
    has_video = bool(video_path is not None and Path(video_path).is_file())
    user_req = analysis_prompt.strip() or (
        "严格保持参考图中的产品外观、颜色、材质与包装一致性，由 AI 自主设计彼此场景、人物手部/穿搭与动作节拍各不相同的带货分镜脚本。"
    )
    if engine == "antigravity":
        read_hint = (
            f"`rea-video decompose` 已提前跑完，结果全部位于 `{rea_out_dir}`（`VIDEO.md`、`video/*.md`、`video/shots/*.md`、`storyboard.jpg`、`shots/shot_*.jpg`），请只使用 `read_file` 查看这些图文资料与参考图即可；"
            if has_video and rea_out_dir
            else "本条记录为纯产品图自主分镜设计模式（无参考视频），请只使用 `read_file` 仔细查看上方全部产品参考图；"
        )
        delivery_rule = f"""7. **极其重要（零阻塞规则）**：
   - {read_hint}
   - **禁止调用 `run_command`，禁止调用 `write_file` 或 `edit_file`（避免触发人工审批弹窗卡住流程）**；
   - 请直接在你的最终回复正文中输出一个严格合法的 ```json ... ``` 代码块（UTF-8，不要在 JSON 内加注释），结构如下：
```json
{{
  "summary": "一句话总结产品卖点与分镜设计要点（镜头数、总时长、节奏风格）",
  "scripts": [
    {{"index": 1, "column": "{script_cols[0]}", "text": "完整分镜脚本1文本..."}},
    ...
  ]
}}
```
   - 务必确保 JSON 语法完全合法且 `scripts` 数组恰好包含 {script_count} 条脚本！"""
    else:
        delivery_rule = f"""7. 直接在最终回复中返回一个合法的 JSON 对象。不要写文件，不要加代码围栏或注释。脚本换行使用 JSON 转义，结构如下：
{{
  "summary": "一句话总结产品卖点与分镜设计要点（镜头数、总时长、节奏风格）",
  "scripts": [
    {{"index": 1, "column": "{script_cols[0]}", "text": "完整分镜脚本1文本..."}},
    ...
  ]
}}
确保 scripts 按列顺序包含 {script_count} 份不同且非空的脚本。桥接程序会校验并保存结果。"""

    if has_video:
        lead = f"请查看参考视频（`rea-video` 预拆解资料）与产品参考图，并严格按用户要求生成 {script_count} 份彼此不同的成品视频分镜脚本。"
        media_block = (
            f"- 产品名称：{product_name}\n"
            f"- 任务名称：{task_name}\n"
            f"- 参考视频：{video_path}\n"
            f"- 参考图：\n{imgs_text}\n"
            f"- rea-video 已预拆解目录（内含 VIDEO.md、video/*.md、storyboard.jpg、shots/shot_*.jpg、breakdown.json）：{rea_out_dir}"
        )
        timeline_rule = """3. **双时间轴对齐与单镜时长红线（最高优先级，高于“保留原片镜头总数”）**：
   - **单镜时长硬红线：每镜必须控制在 2.0～6.5 秒（绝不低于 2.0 秒，绝不超过 8.0 秒）**！MiniMax H3 在 `< 1.5s`（如 `0.5–0.9s`）极短片段下会出现严重仓促跳切与物理穿模；
   - 若用户要求**AI 自主设计分镜**，则参考视频仅作动作与产品效果灵感，可自由重新设计镜头顺序与景别（无需写 `对应原片参考`）；
   - 若用户要求**复刻原片**：合并 `< 1.5s` 极短碎切为 2.0～3.5 秒完整镜，严禁单镜跨多个无关硬切，每镜显式标注 `对应原片参考：00:XX.X-00:YY.Y`；
   - 3～6.5 秒无硬切的连续动作完整保留在**同一镜内**不要切碎；仅当连续动作 > 7 秒必须拆镜时，相邻子镜标注相同 `连续组：...`（如 `连续组：action_1`）并写清状态延续（如 `产品状态：形变中 -> 已形变`）；禁止把全片切换时间表写进单个镜头正文中。
   - **原片旁白/口播复刻**：若 `VIDEO.md`（或 `transcript.json`）中包含 `原片旁白 / 语音识别 (ASR)` 的人声台词，必须在对应镜头的 `声音方向` 中保留或自然改写该旁白台词（明确写出说话人/旁白内容，例如 `声音方向：男声沉稳旁白“...”叠加真实环境音效`），不要丢失原片旁白；严禁添加任何背景音乐/BGM。"""
    else:
        lead = f"本条记录为**「纯产品图 · AI 自主分镜设计模式」**（无参考视频）。请仔细观察下方全部产品参考图，严格锁定参考图中的产品与道具外观，由你**自主创意设计 {script_count} 份彼此不同的高转化带货分镜脚本**。"
        media_block = (
            f"- 创作模式：纯产品图驱动 · AI 自主分镜设计（无参考视频）\n"
            f"- 产品名称：{product_name}\n"
            f"- 任务名称：{task_name}\n"
            f"- 产品参考图：\n{imgs_text}"
        )
        timeline_rule = f"""3. **AI 自主分镜设计与单镜时长红线**：
   - **每镜时长必须控制在 2.5～6.0 秒（绝不低于 2.0 秒，绝不超过 8.0 秒）**，每份脚本建议设计 **4～6 个镜头、总时长 14～24 秒**，节奏舒展自然、首镜有视觉钩子、中段集中展示核心产品动作与效果、尾镜清晰展示完好产品/礼盒；
   - 无需写 `对应原片参考`；**{script_count} 份脚本必须具备明显差异**（不同的美式居家/生活场景、不同的手部/人物穿搭、不同的创意开场与交互视角）；
   - 连续形变/核心演示动作（3～6 秒）优先保留在**同一镜内**；若连续动作跨两镜延续，必须标注相同 `连续组：action_1` 并写明前后 `产品状态`。"""

    return f"""{lead}

【素材路径（本机磁盘）】
{media_block}

【用户提示词与脚本内容要求】
{user_req}

【输出格式与物理真实性规则（极其重要，跨所有品类通用）】
1. 必须生成 **恰好 {script_count} 份彼此不同的分镜脚本**，分别对应飞书列：{', '.join(script_cols)}。
2. 每份脚本文本必须直接适配 video_2 分镜解析器，采用清晰分段的分镜格式（包含简短全局风格与 `镜头1（0-3秒）`、`镜头2（3-6秒）`...，每镜明确画面主体、动作轨迹、运镜、光线、产品一致性细节、同步音效，以及 `产品状态` 与可选的 `连续组`）。
{timeline_rule}
4. **AI 友好物理简化（防透明包装嵌套穿模）**：避免在单镜内安排"开外盒 -> 开透明内盒 -> 撕透明塑料袋 -> 取出产品"等多层透明物嵌套动作，改用物理清晰的硬切结构（如 `镜头A：双手打开外包装盒展示盒内产品` -> 硬切 -> `镜头B：手部直接托举/演示裸品`），避免透明袋穿模。
5. **正向物理忠实描写（原生 H3 仅用正向引导，禁止依赖负面词与文学夸张）**：
   - 所有材质形变与产品效果必须用**正向、自然、符合真实物理规律**的语言直接写明；
   - 若产品本身不会掉渣飞散，**严禁使用"大面积碎裂成多角薄片 / 崩碎 / 炸开 / 碎屑 / 飞散"等夸张词**，应正面写实描述（例如"薄脆表层随按压产生细密网状裂纹但仍紧贴内部软泥，整体随指腹揉捏连贯变形为扁平泥团，表面凝聚完整、无任何碎块脱落"）；
   - 若产品为慢回弹/弹性材质，则如实写明松手后的自然回弹复原过程。
6. **结构化产品状态标注与【全局设定】防破损串味红线**：
   - **【全局设定】/「产品外观锚点」只准描写全新未拆封/未挤压时的外部完好外观与包装结构**（系统会把全局设定自动拼接到每一个镜头！因此严禁在【全局设定】中写“挤压时薄脆壳裂开/露出内部软芯/内包棉花糖内芯/捏压大幅凹陷”等捏后破损、裂壳或隐藏夹心描写；所有裂壳、露芯、凹陷、回弹特征只准写在真正发生挤压形变的核心动作镜内）；
   - 每镜写明 `产品状态：...`（可选：`盒装` / `开盒` / `完好` / `形变中` / `已形变` / `已消耗` / `回弹复原`，或用 `->` 表示变化如 `完好 -> 形变中`、`形变中 -> 已形变`）；
   - 仅当连续形变跨镜延续时填写相同 `连续组：group_1`，独立硬切镜头不填 `连续组`。
{delivery_rule}
"""


def build_antigravity_batch_prompt_replicate(
    *,
    pending_rows: list[dict[str, Any]],
    analysis_prompt: str,
    script_count: int,
    script_cols: list[str],
    job_id: str,
) -> str:
    user_req = analysis_prompt.strip() or (
        "严格保持参考图中的产品与道具外观一致性，由 AI 自主设计彼此场景、人物手部/穿搭与动作节奏各不相同的带货分镜脚本。"
    )
    items_blocks: list[str] = []
    any_video = False
    any_image_only = False
    for idx, row in enumerate(pending_rows, start=1):
        rid = row["rid"]
        imgs_text = "\n".join(f"  - {p}" for p in row["image_locals"]) if row["image_locals"] else "  - (无参考图)"
        has_vid = bool(row.get("video_local") and Path(row["video_local"]).is_file())
        if has_vid:
            any_video = True
            items_blocks.append(
                f"### 第 {idx}/{len(pending_rows)} 条记录（record_id: `{rid}` · 含参考视频 + 参考图）\n"
                f"- 产品名称：{row['product_name']}\n"
                f"- 任务名称：{row['task_name']}\n"
                f"- 参考视频：{row['video_local']}\n"
                f"- 参考图：\n{imgs_text}\n"
                f"- rea-video 已预拆解目录：{row['rea_out']}\n"
                f"- 本条输出文件路径（位于你当前对话的 `<Artifact Directory Path>/scratch/` 内）：`scripts_{rid}.json`"
            )
        else:
            any_image_only = True
            items_blocks.append(
                f"### 第 {idx}/{len(pending_rows)} 条记录（record_id: `{rid}` · 纯产品图 · AI 自主分镜设计模式）\n"
                f"- 创作模式：无参考视频，请根据下方全部产品参考图自主设计镜头与动作效果\n"
                f"- 产品名称：{row['product_name']}\n"
                f"- 任务名称：{row['task_name']}\n"
                f"- 产品参考图：\n{imgs_text}\n"
                f"- 本条输出文件路径（位于你当前对话的 `<Artifact Directory Path>/scratch/` 内）：`scripts_{rid}.json`"
            )
    tasks_section = "\n\n".join(items_blocks)
    single_note = (
        "\n   - （本批次仅 1 条记录，你也可以直接将严格合法的 ```json ... ``` 代码块输出在最终回复正文中。）"
        if len(pending_rows) == 1
        else ""
    )
    if any_video and any_image_only:
        intro = f"请在**当前这一个固定对话内**按顺序逐条处理本批次全部 {len(pending_rows)} 条飞书记录（批次 `{job_id}`，含参考视频行与纯产品图自主设计行），并为**每一条记录**生成恰好 {script_count} 份彼此不同的成品视频分镜脚本。"
        read_rule = "含参考视频的行其 `rea-video decompose` 已提前跑完（位于各自 `rea_out` 目录）；纯产品图行无需读取 `rea_out`，直接用 `read_file` 查看全部产品参考图即可；请**只使用 `read_file`** 查看资料与参考图；"
    elif any_image_only:
        intro = f"本批次全部 {len(pending_rows)} 条记录均为**「纯产品图 · AI 自主分镜设计模式」**（批次 `{job_id}`，无参考视频）。请在**当前这一个固定对话内**按顺序逐条读取每条记录的产品参考图，严格锁定参考图中的产品与道具外观，为**每一条记录**自主创意设计恰好 {script_count} 份彼此不同的带货分镜脚本。"
        read_rule = "本批次均为纯产品图驱动（无参考视频，无 `rea_out` 目录），请**只使用 `read_file`** 仔细查看每条记录的全部产品参考图；"
    else:
        intro = f"请使用 rea-video 技能，在**当前这一个固定对话内**按顺序逐条解析本批次全部 {len(pending_rows)} 条飞书参考视频记录（批次 `{job_id}`），并为**每一条记录**生成恰好 {script_count} 份彼此不同的成品视频分镜脚本。"
        read_rule = "每条记录的 `rea-video decompose` 已提前跑完，结果位于各自的 `rea_out` 目录（`VIDEO.md`、`video/*.md`、`video/shots/*.md`、`storyboard.jpg`、`shots/shot_*.jpg`），请**只使用 `read_file`** 查看这些资料与参考图；"

    return f"""{intro}

【用户提示词与脚本内容要求（全部记录均须严格遵守）】
{user_req}

【待处理记录列表（共 {len(pending_rows)} 条，请严格按 1 -> {len(pending_rows)} 顺序逐条处理）】
{tasks_section}

【输出格式与零阻塞执行规则（极其重要，跨所有品类通用）】
1. **严格逐条执行（固定单会话）**：不要新建其他对话，不要把多条记录合并进同一个 JSON。每条记录必须生成 **恰好 {script_count} 份彼此不同的分镜脚本**，分别对应飞书列：{', '.join(script_cols)}。
2. **分镜设计与单镜时长红线（最高优先级）**：
   - 每份脚本文本必须直接适配 video_2 分镜解析器（简短全局风格 + `镜头1（0-3秒）`、`镜头2（3-6秒）`...，每镜明确画面主体、动作轨迹、运镜、光线、产品一致性细节、同步音效及 `产品状态`）；
   - **硬红线：每镜时长必须在 2.0～6.5 秒内（建议 2.5～6.0 秒，绝不输出 <2.0 秒的极短碎切，绝不超过 8 秒）**！
   - **纯产品图行（或用户要求 AI 自主设计分镜时）**：自主设计 4～6 个镜头（总长 14～24 秒），无需写 `对应原片参考`，严格保证产品/道具外观忠于参考图且 {script_count} 份脚本在场景、手部/人物与创意角度上彼此不同；
   - **参考视频复刻行**：若原片含连续 `< 1.5s` 极短快切，合并精简为 2～3 个 2.0～3.5 秒完整动作镜，每镜注明 `对应原片参考：00:XX.X-00:YY.Y` 且不跨无关硬切；3～6.5 秒连续单动作保留在**同一镜内**不要切碎；仅当连续动作 >7 秒必须拆镜时，相邻子镜标注相同 `连续组：action_1` 并写明状态延续。
3. **AI 友好物理简化 & 正向物理忠实描写**：
   - 避免单镜内多层透明包装嵌套取出（外盒 -> 透明硬盒 -> 透明塑料袋），改用清晰硬切（开外盒展示 -> 硬切 -> 手持裸品特写/核心演示），杜绝透明袋穿模；
   - 原生 H3 仅用正向引导，必须用**正向、自然、符合真实物理规律**的描写：产品本身无掉渣/碎屑飞散时，严禁使用"大面积碎裂成多角薄片 / 崩碎 / 炸开 / 碎屑"等夸张词，应正面写实描述（如"表层产生细密网状裂纹但仍紧贴软泥本体，整体连贯揉捏变形、凝聚完整无脱落"）；若产品为慢回弹/弹性材质则如实写明自然回弹。
   - **【全局设定】防破损串味**：`【全局设定】` / `产品外观锚点` 会被拼接到全部镜头，只准写全新完好态外部特征与包装结构，严禁写“挤压时裂开/露出内部软芯/内包夹心/大幅凹陷”等捏后破损或内芯描写（仅限核心挤压动作镜书写）；
   - 每镜附带 `产品状态：...`（`盒装` / `开盒` / `完好` / `形变中` / `已形变` / `已消耗` / `回弹复原`，支持 `A -> B`），仅连续形变跨镜延续时填写相同 `连续组：...`。
4. **零审批阻塞规则**：
   - {read_rule}
   - **禁止调用 `run_command`，禁止调用 `write_file` 或 `edit_file`**（写 `.gemini` 目录会触发系统保护边界拒权，写外部路径会触发审批弹窗卡住流程！）；
   - 请按 1 -> {len(pending_rows)} 顺序阅读每条记录的参考资料与参考图后，**直接在你的最终回复正文中，为每一条记录各输出一个独立的严格合法 UTF-8 ```json ... ``` 代码块**（共 {len(pending_rows)} 个代码块，不要合并进同一个 JSON，不要在 JSON 内写注释，每块必须包含对应的 `"record_id"`），JSON 结构如下：
```json
{{
  "record_id": "<该条记录的 record_id>",
  "summary": "一句话总结产品卖点与分镜设计要点（镜头数、总时长、节奏风格）",
  "scripts": [
    {{"index": 1, "column": "{script_cols[0]}", "text": "完整分镜脚本1文本..."}},
    ...
  ]
}}
```
   - 桥接程序会自动从你的回复正文中提取全部 {len(pending_rows)} 个 JSON 并回写飞书，无需写任何本地文件。{single_note}
"""


def _action_tag_rules(script_count: int) -> str:
    return (
        "   - **单动作参考标注（每镜必写一行）**：在每个镜头里增加字段 `动作参考：启用` 或 `动作参考：无`；\n"
        "     全片**仅最核心的 1 个产品动作/效果演示镜头**写 `动作参考：启用`（该镜头将单独绑定一段「单动作参考视频」来带出真实动作质感），\n"
        "     开场钩子、开盒/包装展示、产品陈列、收尾镜头一律写 `动作参考：无`（纯产品图生成）；\n"
        "     脚本内容完全由你根据产品参考图自主设计，**不需要、也不要**写 `对应原片参考` 或任何原片时间轴。"
    )


def build_agent_prompt(
    *,
    image_paths: list[Path],
    output_json_path: Path,
    product_name: str,
    task_name: str,
    analysis_prompt: str,
    script_count: int,
    script_cols: list[str],
    engine: str = "codex",
    has_action_video: bool = False,
) -> str:
    imgs_text = "\n".join(f"- {p}" for p in image_paths) if image_paths else "- (无参考图)"
    user_req = analysis_prompt.strip() or (
        "严格保持参考图中的产品外观、颜色、材质与包装一致性，由 AI 自主设计彼此场景、人物手部/穿搭与动作节拍各不相同的带货分镜脚本。"
    )
    if engine == "antigravity":
        delivery_rule = f"""7. **极其重要（零阻塞规则）**：
   - 请只使用 `read_file` 仔细查看上方全部产品参考图；
   - **禁止调用 `run_command`，禁止调用 `write_file` 或 `edit_file`（避免触发人工审批弹窗卡住流程）**；
   - 请直接在你的最终回复正文中输出一个严格合法的 ```json ... ``` 代码块（UTF-8，不要在 JSON 内加注释），结构如下：
```json
{{
  "summary": "一句话总结产品卖点与分镜设计要点（镜头数、总时长、节奏风格）",
  "scripts": [
    {{"index": 1, "column": "{script_cols[0]}", "text": "完整分镜脚本1文本..."}},
    ...
  ]
}}
```
   - 务必确保 JSON 语法完全合法且 `scripts` 数组恰好包含 {script_count} 条脚本！"""
    else:
        delivery_rule = f"""7. 直接在最终回复中返回一个合法的 JSON 对象。不要写文件，不要加代码围栏或注释。脚本换行使用 JSON 转义，结构如下：
{{
  "summary": "一句话总结产品卖点与分镜设计要点（镜头数、总时长、节奏风格）",
  "scripts": [
    {{"index": 1, "column": "{script_cols[0]}", "text": "完整分镜脚本1文本..."}},
    ...
  ]
}}
确保 scripts 按列顺序包含 {script_count} 份不同且非空的脚本。桥接程序会校验并保存结果。"""

    action_note = (
        "\n- 备注：本行已上传单动作参考视频，仅用于你标记 `动作参考：启用` 的那 1 个核心动作镜头；脚本请完全按产品图自主设计。"
        if has_action_video
        else ""
    )
    return f"""请仔细观察下方全部产品参考图，严格锁定参考图中的产品与道具外观，由你**自主创意设计 {script_count} 份彼此不同的高转化带货分镜脚本**（脚本仅依据产品参考图设计）。

【素材路径（本机磁盘）】
- 创作模式：产品图驱动 · AI 自主分镜设计
- 产品名称：{product_name}
- 任务名称：{task_name}
- 产品参考图：
{imgs_text}{action_note}

【用户提示词与脚本内容要求】
{user_req}

【输出格式与物理真实性规则（极其重要，跨所有品类通用）】
1. 必须生成 **恰好 {script_count} 份彼此不同的分镜脚本**，分别对应飞书列：{', '.join(script_cols)}。
2. 每份脚本文本必须直接适配 video_2 分镜解析器，采用清晰分段的分镜格式（包含简短全局风格与 `镜头1（0-3秒）`、`镜头2（3-6秒）`...，每镜明确画面主体、动作轨迹、运镜、光线、产品一致性细节、同步音效，以及 `产品状态`、`动作参考` 与可选的 `连续组`）。
3. **AI 自主分镜设计与单镜时长红线**：
   - **每镜时长必须控制在 2.5～6.0 秒（绝不低于 2.0 秒，绝不超过 8.0 秒）**，每份脚本建议设计 **4～6 个镜头、总时长 14～24 秒**，节奏舒展自然、首镜有视觉钩子、中段集中展示核心产品动作与效果、尾镜清晰展示完好产品/礼盒；
   - **{script_count} 份脚本必须具备明显差异**（不同的美式居家/生活场景、不同的手部/人物穿搭、不同的创意开场与交互视角）；
   - 连续形变/核心演示动作（3～6 秒）优先保留在**同一镜内**；若连续动作跨两镜延续，必须标注相同 `连续组：action_1` 并写明前后 `产品状态`。
{_action_tag_rules(script_count)}
4. **AI 友好物理简化（防透明包装嵌套穿模）**：避免在单镜内安排"开外盒 -> 开透明内盒 -> 撕透明塑料袋 -> 取出产品"等多层透明物嵌套动作，改用物理清晰的硬切结构（如 `镜头A：双手打开外包装盒展示盒内产品` -> 硬切 -> `镜头B：手部直接托举/演示裸品`），避免透明袋穿模。
5. **正向物理忠实描写（原生 H3 仅用正向引导，禁止依赖负面词与文学夸张）**：
   - 所有材质形变与产品效果必须用**正向、自然、符合真实物理规律**的语言直接写明；
   - 若产品本身不会掉渣飞散，**严禁使用"大面积碎裂成多角薄片 / 崩碎 / 炸开 / 碎屑 / 飞散"等夸张词**，应正面写实描述；
   - 若产品为慢回弹/弹性材质，则如实写明松手后的自然回弹复原过程。
6. **结构化产品状态标注与【全局设定】防破损串味红线**：
   - **【全局设定】/「产品外观锚点」只准描写全新未拆封/未挤压时的外部完好外观与包装结构**（系统会把全局设定自动拼接到每一个镜头！因此严禁在【全局设定】中写“挤压时薄脆壳裂开/露出内部软芯/内包棉花糖内芯/捏压大幅凹陷”等捏后破损、裂壳或隐藏夹心描写；所有裂壳、露芯、凹陷、回弹特征只准写在唯一标有 `动作参考：启用` 的核心动作镜及紧随其后的效果展示镜内）；
   - 每镜写明 `产品状态：...`（可选：`盒装` / `开盒` / `完好` / `形变中` / `已形变` / `已消耗` / `回弹复原`，或用 `->` 表示变化如 `完好 -> 形变中`）；
   - 仅当连续形变跨镜延续时填写相同 `连续组：group_1`，独立硬切镜头不填 `连续组`。
{delivery_rule}
"""


def build_antigravity_batch_prompt(
    *,
    pending_rows: list[dict[str, Any]],
    analysis_prompt: str,
    script_count: int,
    script_cols: list[str],
    job_id: str,
) -> str:
    user_req = analysis_prompt.strip() or (
        "严格保持参考图中的产品与道具外观一致性，由 AI 自主设计彼此场景、人物手部/穿搭与动作节奏各不相同的带货分镜脚本。"
    )
    items_blocks: list[str] = []
    for idx, row in enumerate(pending_rows, start=1):
        rid = row["rid"]
        imgs_text = "\n".join(f"  - {p}" for p in row["image_locals"]) if row["image_locals"] else "  - (无参考图)"
        action_note = (
            "\n- 备注：本行已上传单动作参考视频，仅用于你标记 `动作参考：启用` 的那 1 个核心动作镜头"
            if row.get("video_local")
            else ""
        )
        items_blocks.append(
            f"### 第 {idx}/{len(pending_rows)} 条记录（record_id: `{rid}` · 产品图驱动 · AI 自主分镜设计）\n"
            f"- 产品名称：{row['product_name']}\n"
            f"- 任务名称：{row['task_name']}\n"
            f"- 产品参考图：\n{imgs_text}{action_note}\n"
            f"- 本条输出文件路径（位于你当前对话的 `<Artifact Directory Path>/scratch/` 内）：`scripts_{rid}.json`"
        )
    tasks_section = "\n\n".join(items_blocks)
    single_note = (
        "\n   - （本批次仅 1 条记录，你也可以直接将严格合法的 ```json ... ``` 代码块输出在最终回复正文中。）"
        if len(pending_rows) == 1
        else ""
    )
    intro = (
        f"请在**当前这一个固定对话内**按顺序逐条处理本批次全部 {len(pending_rows)} 条飞书记录（批次 `{job_id}`）。"
        f"每条记录请读取其产品参考图，严格锁定产品与道具外观，为**每一条记录**自主创意设计恰好 {script_count} 份彼此不同的带货分镜脚本（仅依据产品参考图设计）。"
    )
    return f"""{intro}

【用户提示词与脚本内容要求（全部记录均须严格遵守）】
{user_req}

【待处理记录列表（共 {len(pending_rows)} 条，请严格按 1 -> {len(pending_rows)} 顺序逐条处理）】
{tasks_section}

【输出格式与零阻塞执行规则（极其重要，跨所有品类通用）】
1. **严格逐条执行（固定单会话）**：不要新建其他对话，不要把多条记录合并进同一个 JSON。每条记录必须生成 **恰好 {script_count} 份彼此不同的分镜脚本**，分别对应飞书列：{', '.join(script_cols)}。
2. **分镜设计与单镜时长红线（最高优先级）**：
   - 每份脚本文本必须直接适配 video_2 分镜解析器（简短全局风格 + `镜头1（0-3秒）`、`镜头2（3-6秒）`...，每镜明确画面主体、动作轨迹、运镜、光线、产品一致性细节、同步音效、`产品状态` 及 `动作参考`）；
   - **硬红线：每镜时长必须在 2.5～6.0 秒内（绝不输出 <2.0 秒的极短碎切，绝不超过 8 秒）**，每份脚本 4～6 个镜头（总长 14～24 秒），{script_count} 份脚本在场景、手部/人物与创意角度上必须彼此不同；
   - 无需写 `对应原片参考`；
{_action_tag_rules(script_count)}
3. **AI 友好物理简化 & 正向物理忠实描写**：
   - 避免单镜内多层透明包装嵌套取出，改用清晰硬切（开外盒展示 -> 硬切 -> 手持裸品特写/核心演示），杜绝透明袋穿模；
   - 原生 H3 仅用正向引导：产品本身无掉渣/碎屑飞散时，严禁使用"崩碎 / 炸开 / 碎屑飞散"等夸张词，应正面写实描述；弹性/慢回弹材质如实写明自然回弹。
   - **【全局设定】防破损串味**：`【全局设定】` / `产品外观锚点` 会被拼接到全部镜头，只准写全新完好态外部特征与包装结构，严禁写“挤压时裂开/露出内部软芯/内包夹心/大幅凹陷”等捏后破损或内芯描写（仅限核心挤压动作镜书写）；
   - 每镜附带 `产品状态：...`（`盒装` / `开盒` / `完好` / `形变中` / `已形变` / `已消耗` / `回弹复原`，支持 `A -> B`），仅连续形变跨镜延续时填写相同 `连续组：...`。
4. **零审批阻塞规则**：
   - 请**只使用 `read_file`** 仔细查看每条记录的全部产品参考图；
   - **禁止调用 `run_command`，禁止调用 `write_file` 或 `edit_file`**（写 `.gemini` 目录会触发系统保护边界拒权，写外部路径会触发审批弹窗卡住流程！）；
   - 请按 1 -> {len(pending_rows)} 顺序看完每条记录的产品参考图后，**直接在你的最终回复正文中，为每一条记录各输出一个独立的严格合法 UTF-8 ```json ... ``` 代码块**（共 {len(pending_rows)} 个代码块，不要合并进同一个 JSON，不要在 JSON 内写注释，每块必须包含对应的 `"record_id"`），JSON 结构如下：
```json
{{
  "record_id": "<该条记录的 record_id>",
  "summary": "一句话总结产品卖点与分镜设计要点（镜头数、总时长、节奏风格）",
  "scripts": [
    {{"index": 1, "column": "{script_cols[0]}", "text": "完整分镜脚本1文本..."}},
    ...
  ]
}}
```
   - 桥接程序会自动从你的回复正文中提取全部 {len(pending_rows)} 个 JSON 并回写飞书，无需写任何本地文件。{single_note}
"""


def _extract_all_json_dicts_from_text(text: str) -> list[dict[str, Any]]:
    if not text:
        return []
    found: list[dict[str, Any]] = []
    # 1. Try fenced ```json ... ``` blocks
    for block in re.findall(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text):
        try:
            obj = json.loads(block)
            if isinstance(obj, dict) and isinstance(obj.get("scripts"), list) and obj["scripts"]:
                found.append(obj)
        except Exception:
            continue
    if found:
        return found
    # 2. Try direct parse
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and isinstance(obj.get("scripts"), list) and obj["scripts"]:
                return [obj]
        except Exception:
            pass
    # 3. Try greedy outer braces
    m = re.search(r"\{[\s\S]*\"scripts\"[\s\S]*\}", text)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and isinstance(obj.get("scripts"), list) and obj["scripts"]:
                return [obj]
        except Exception:
            pass
    return []


def _extract_json_dict_from_text(text: str) -> dict[str, Any] | None:
    items = _extract_all_json_dicts_from_text(text)
    return items[-1] if items else None


def _extract_batch_scripts_from_antigravity(
    conv_id: str,
    remaining_rids: set[str],
    total_pending: int,
) -> dict[str, dict[str, Any]]:
    """Collect any newly ready per-record script JSONs from scratch files OR transcript logs."""
    results: dict[str, dict[str, Any]] = {}
    if not conv_id or not remaining_rids:
        return results
    brain_root = Path.home() / ".gemini" / "antigravity" / "brain" / conv_id

    # 1. Primary source: zero-approval artifact scratch files written by the conversation
    for rid in list(remaining_rids):
        for cand in (
            brain_root / "scratch" / f"scripts_{rid}.json",
            brain_root / f"scripts_{rid}.json",
        ):
            if cand.is_file() and cand.stat().st_size > 20:
                try:
                    obj = json.loads(cand.read_text(encoding="utf-8-sig"))
                    if isinstance(obj, dict) and isinstance(obj.get("scripts"), list) and obj["scripts"]:
                        results[rid] = obj
                        break
                except Exception:
                    pass

    still_missing = remaining_rids - set(results.keys())
    if not still_missing:
        return results

    # 2. Fallback source: transcript_full.jsonl / transcript.jsonl (write_file Content OR assistant text)
    logs_dir = brain_root / ".system_generated" / "logs"
    for fname in ("transcript_full.jsonl", "transcript.jsonl"):
        tpath = logs_dir / fname
        if not tpath.is_file():
            continue
        try:
            lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except Exception:
                continue
            if entry.get("type") != "PLANNER_RESPONSE":
                continue

            # A. Check write_file tool_calls
            for tc in entry.get("tool_calls") or []:
                if tc.get("name") != "write_file":
                    continue
                args = tc.get("args") or {}
                raw_path = str(args.get("Path") or "")
                raw_content = args.get("Content")
                if not isinstance(raw_content, str):
                    continue
                try:
                    unwrapped = json.loads(raw_content) if raw_content.startswith('"') else raw_content
                except Exception:
                    unwrapped = raw_content
                if not isinstance(unwrapped, str):
                    continue
                for obj in _extract_all_json_dicts_from_text(unwrapped):
                    matched_rid = str(obj.get("record_id") or "").strip()
                    if not matched_rid:
                        for cand_rid in still_missing:
                            if cand_rid in raw_path:
                                matched_rid = cand_rid
                                break
                    if not matched_rid and total_pending == 1 and len(still_missing) == 1:
                        matched_rid = next(iter(still_missing))
                    if matched_rid in still_missing and matched_rid not in results:
                        results[matched_rid] = obj

            # B. Check assistant text response / content
            for field in ("response", "content", "text"):
                val = entry.get(field)
                if not isinstance(val, str):
                    continue
                for obj in _extract_all_json_dicts_from_text(val):
                    matched_rid = str(obj.get("record_id") or "").strip()
                    if not matched_rid and total_pending == 1 and len(still_missing) == 1:
                        matched_rid = next(iter(still_missing))
                    if matched_rid in still_missing and matched_rid not in results:
                        results[matched_rid] = obj

            still_missing = remaining_rids - set(results.keys())
            if not still_missing:
                return results
    return results


def _extract_scripts_from_antigravity_transcript(conv_id: str) -> dict[str, Any] | None:
    res = _extract_batch_scripts_from_antigravity(conv_id, {"__single__"}, total_pending=1)
    return res.get("__single__")


def _parse_codex_jsonl_stdout(stdout: str) -> tuple[str | None, str]:
    thread_id: str | None = None
    last_agent_text = ""
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "thread.started" and ev.get("thread_id"):
            thread_id = str(ev["thread_id"]).strip()
        elif not thread_id and ev.get("session_id"):
            thread_id = str(ev["session_id"]).strip()
        if ev.get("type") == "item.completed":
            item = ev.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                last_agent_text = item["text"]
    return thread_id, last_agent_text


_BRIDGE_SHOT_RANGE_RE = re.compile(
    r"^(\s*(?:#{1,6}\s*|\*\*)?(?:分镜|镜头)\s*)(\d+)(\s*[（(]\s*)(\d+(?:\.\d+)?)\s*(?:秒|s|S)?\s*[-–—~～到至]\s*(\d+(?:\.\d+)?)\s*(?:秒|s|S)?(\s*[)）])(.*)$"
)


def normalize_script_shot_durations(
    text: str,
    *,
    max_seconds: float = MAX_SHOT_SECONDS_HARD,
    target_seconds: float = TARGET_SUBSHOT_SECONDS,
) -> str:
    """Deterministically subdivide any shot header spanning > max_seconds into <= max_seconds sub-shots."""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = raw.split("\n")
    blocks: list[tuple[re.Match[str] | None, list[str]]] = []
    preamble: list[str] = []
    cur_match: re.Match[str] | None = None
    cur_lines: list[str] = []
    for line in lines:
        m = _BRIDGE_SHOT_RANGE_RE.match(line)
        if m:
            if cur_match is not None:
                blocks.append((cur_match, cur_lines))
            cur_match = m
            cur_lines = []
        elif cur_match is not None:
            cur_lines.append(line)
        else:
            preamble.append(line)
    if cur_match is not None:
        blocks.append((cur_match, cur_lines))
    if not blocks:
        return text

    needs_split = False
    for m, _ in blocks:
        assert m is not None
        if float(m.group(5)) - float(m.group(4)) > max_seconds + 1e-6:
            needs_split = True
            break
    if not needs_split:
        return text

    out_lines = list(preamble)
    next_order = 1
    for m, body_lines in blocks:
        assert m is not None
        prefix, _, lparen, s_str, e_str, rparen, tail = m.groups()
        start_t, end_t = float(s_str), float(e_str)
        dur = end_t - start_t
        if dur <= max_seconds + 1e-6:
            out_lines.append(f"{prefix}{next_order}{lparen}{start_t:g}-{end_t:g}秒{rparen}{tail}")
            out_lines.extend(body_lines)
            next_order += 1
            continue
        parts = max(2, math.ceil(dur / target_seconds))
        while (dur / parts) > max_seconds + 1e-6:
            parts += 1
        step = dur / parts
        for i in range(parts):
            sub_s = round(start_t + i * step, 1)
            sub_e = round(end_t if i == parts - 1 else start_t + (i + 1) * step, 1)
            sub_tail = f"{tail}（拆分段 {i + 1}/{parts}）" if tail.strip() else f"（拆分段 {i + 1}/{parts}）"
            out_lines.append(f"{prefix}{next_order}{lparen}{sub_s:g}-{sub_e:g}秒{rparen}{sub_tail}")
            out_lines.extend(body_lines)
            next_order += 1
    return "\n".join(out_lines)


def parse_scripts_output(output_json_path: Path, fallback_text: str, script_cols: list[str], raw_obj: dict[str, Any] | None = None) -> tuple[str, list[dict[str, Any]]]:
    if raw_obj is None:
        if output_json_path.is_file():
            raw_obj = json.loads(output_json_path.read_text(encoding="utf-8-sig"))
        elif fallback_text:
            raw_obj = _extract_json_dict_from_text(fallback_text)
    if not isinstance(raw_obj, dict) or not isinstance(raw_obj.get("scripts"), list):
        raise RuntimeError(f"Agent 未输出合法的 scripts_out.json ({output_json_path})")
    summary = str(raw_obj.get("summary") or "")
    out: list[dict[str, Any]] = []
    for i, col in enumerate(script_cols, start=1):
        entry = raw_obj["scripts"][i - 1] if i - 1 < len(raw_obj["scripts"]) else None
        if isinstance(entry, dict):
            txt = str(entry.get("text") or "").strip()
        elif isinstance(entry, str):
            txt = entry.strip()
        else:
            txt = ""
        if txt:
            txt = normalize_script_shot_durations(txt, max_seconds=MAX_SHOT_SECONDS_HARD, target_seconds=TARGET_SUBSHOT_SECONDS)
            out.append({"index": i, "column": col, "text": txt})
    if not out:
        raise RuntimeError("生成的脚本列表为空")
    # Always persist canonical normalized JSON to output_json_path
    output_json_path.write_text(
        json.dumps({"summary": summary, "scripts": out}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary, out


def run_codex_engine(
    prompt: str,
    work_dir: Path,
    output_json_path: Path,
    script_cols: list[str],
    *,
    session_root: Path | None = None,
    thread_id: str | None = None,
    image_paths: list[Path] | None = None,
) -> tuple[str, list[dict[str, Any]], str | None]:
    codex_exe = find_codex_exe()
    if not codex_exe:
        raise RuntimeError("未在本机找到 codex.exe，请先安装 Codex 或切换为 Antigravity 引擎")
    last_msg = work_dir / "codex_last_message.txt"
    if last_msg.exists():
        last_msg.unlink()
    cwd_root = session_root or work_dir
    # Desktop model IDs and reasoning settings may not be available to CLI logins.
    # Keep the login and use the CLI's account default on both new and resumed turns.
    cmd = [codex_exe, "exec", "--sandbox", "read-only", "-C", str(cwd_root)]
    if thread_id:
        cmd.append("resume")
        log(f"Resuming fixed batch Codex conversation {thread_id} for {work_dir.name}")
    else:
        log(f"Starting fixed batch Codex conversation in {cwd_root} for {work_dir.name}")
    cmd.extend(["--ignore-user-config", "--skip-git-repo-check", "--json", "-o", str(last_msg)])
    for path in image_paths or []:
        cmd.extend(["-i", str(path.resolve())])
    if thread_id:
        cmd.append(thread_id)
    cmd.append("-")
    proc = subprocess.run(
        cmd,
        input=prompt,
        env=build_tool_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
    )
    parsed_tid, agent_msg = _parse_codex_jsonl_stdout(proc.stdout or "")
    effective_tid = parsed_tid or thread_id
    if proc.returncode != 0:
        reason = (proc.stderr or proc.stdout or "")[-500:]
        for line in reversed((proc.stdout or "").splitlines()):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "turn.failed":
                error = event.get("error")
                if isinstance(error, dict) and error.get("message"):
                    reason = str(error["message"])[:500]
                    break
        raise RuntimeError(f"Codex 执行失败 (code={proc.returncode}): {reason}")
    reply = last_msg.read_text(encoding="utf-8-sig") if last_msg.is_file() else ""
    raw = _extract_json_dict_from_text(reply.strip() or agent_msg or "")
    entries = raw.get("scripts") if isinstance(raw, dict) else None
    if not isinstance(entries, list) or len(entries) != len(script_cols):
        raise RuntimeError(f"Codex 未返回完整的 {len(script_cols)} 份脚本，已保留原有结果")
    texts = [e.get("text") if isinstance(e, dict) else e for e in entries]
    if any(not isinstance(t, str) or not t.strip() for t in texts) or len({t.strip() for t in texts}) != len(texts):
        raise RuntimeError("Codex 返回了空白或重复脚本，已保留原有结果")
    summary, scripts = parse_scripts_output(output_json_path, "", script_cols, raw_obj=raw)
    return summary, scripts, effective_tid


ANTIGRAVITY_MAX_ROWS_PER_CHUNK = 6


def _run_antigravity_chunk_once(
    *,
    job_id: str,
    chunk_rows: list[dict[str, Any]],
    chunk_label: str,
    analysis_prompt: str,
    script_count: int,
    script_cols: list[str],
    on_row_ready: Any,
    script_source: str = "product_images",
) -> tuple[str, list[dict[str, Any]]]:
    """Run one Antigravity conversation for a bounded slice of rows; returns (conv_id, unfinished_rows)."""
    addr, csrf = load_antigravity_endpoint(verify=True)
    if not addr or not csrf:
        raise RuntimeError(
            "未检测到在线的本地 Antigravity ConversationService 端点。请确保 Antigravity 客户端已打开后重试。"
        )
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }
    _batch_builder = (
        build_antigravity_batch_prompt_replicate
        if script_source == "reference_video"
        else build_antigravity_batch_prompt
    )
    prompt = _batch_builder(
        pending_rows=chunk_rows,
        analysis_prompt=analysis_prompt,
        script_count=script_count,
        script_cols=script_cols,
        job_id=job_id,
    )
    title = f"飞书批量脚本生成 · {job_id[-8:]} {chunk_label}（{len(chunk_rows)}条）"[:80]
    log(f"Creating Antigravity conversation via http://{addr} for {chunk_label} ({len(chunk_rows)} rows, {job_id})")
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            f"http://{addr}/product.v1.ConversationService/CreateConversation",
            headers=headers,
            json={
                "title": title,
                "tags": ["feishu-sync", "rea-video" if script_source == "reference_video" else "image-storyboard", f"batch-{job_id[-8:]}"],
                "prompt": [{"text": prompt}],
            },
        )
        if resp.status_code != 200:
            raise RuntimeError(f"调用 Antigravity CreateConversation 失败: HTTP {resp.status_code} {resp.text[:300]}")
        conv_id = ((resp.json().get("conversation") or {}).get("id")) or ""
    log(f"Antigravity conversation started: {conv_id} for {chunk_label} ({len(chunk_rows)} rows)")
    post_progress(
        job_id,
        status="analyzing",
        current_stage=f"Antigravity 会话（{conv_id[:8]}）正在生成分批 {chunk_label}（本批 {len(chunk_rows)} 条）…",
        log=f"启动 Antigravity 会话 {conv_id} 处理分批 {chunk_label}（{len(chunk_rows)} 条记录）",
    )

    row_by_rid = {row["rid"]: row for row in chunk_rows}
    remaining = set(row_by_rid.keys())
    total_chunk = len(chunk_rows)
    deadline = time.time() + max(900, 600 * total_chunk)

    def _collect_and_flush() -> None:
        if not remaining:
            return
        for rid in list(remaining):
            row = row_by_rid[rid]
            out_p = row["scripts_out_path"]
            if out_p.is_file() and out_p.stat().st_size > 20:
                try:
                    summary, scripts = parse_scripts_output(out_p, "", script_cols)
                    if len(scripts) >= script_count:
                        log(f"Detected scripts_out.json for {rid} ({len(scripts)} scripts) in conv {conv_id}")
                        on_row_ready(row, summary, scripts)
                        remaining.discard(rid)
                except Exception:
                    pass
        if not remaining:
            return
        extracted_map = _extract_batch_scripts_from_antigravity(conv_id, remaining, total_chunk)
        for rid, raw_obj in extracted_map.items():
            if rid not in remaining:
                continue
            row = row_by_rid[rid]
            try:
                summary, scripts = parse_scripts_output(row["scripts_out_path"], "", script_cols, raw_obj=raw_obj)
                if len(scripts) >= script_count:
                    log(f"Extracted {len(scripts)} scripts for {rid} ({row['product_name']}) from Antigravity conv {conv_id}!")
                    on_row_ready(row, summary, scripts)
                    remaining.discard(rid)
            except Exception as exc:
                log(f"Waiting for complete JSON on {rid}: {exc}")

    while time.time() < deadline and remaining:
        _collect_and_flush()
        if not remaining:
            return conv_id, []
        if conv_id:
            try:
                st = httpx.post(
                    f"http://{addr}/product.v1.ConversationService/GetConversation",
                    headers=headers,
                    json={"conversationId": conv_id},
                    timeout=10.0,
                )
                if st.status_code == 200:
                    run_state = ((st.json().get("conversation") or {}).get("state") or {}).get("runState")
                    if run_state == "RUN_STATE_IDLE":
                        time.sleep(3)
                        _collect_and_flush()
                        unfinished = [r for r in chunk_rows if r["rid"] in remaining]
                        return conv_id, unfinished
            except Exception:
                pass
        time.sleep(4)

    unfinished = [r for r in chunk_rows if r["rid"] in remaining]
    return conv_id, unfinished


def run_antigravity_batch_engine(
    *,
    job_id: str,
    pending_rows: list[dict[str, Any]],
    analysis_prompt: str,
    script_count: int,
    script_cols: list[str],
    on_row_ready: Any,
    script_source: str = "product_images",
) -> str:
    """Process all pending rows via Antigravity in bounded chunks (<=6 rows/conv) with auto-continuation."""
    still_needed: list[dict[str, Any]] = []
    for row in pending_rows:
        out_p = row["scripts_out_path"]
        if out_p.exists():
            cached = try_read_valid_scripts_json(out_p, script_cols)
            if cached is not None:
                summary_c, scripts_c = cached
                log(f"Reusing valid pre-generated scripts_out.json for {row['rid']} ({row['product_name']})")
                on_row_ready(row, summary_c, scripts_c, "antigravity")
                continue
            out_p.unlink()
        still_needed.append(row)
    pending_rows = still_needed
    if not pending_rows:
        return "cached"

    chunks = [
        pending_rows[i : i + ANTIGRAVITY_MAX_ROWS_PER_CHUNK]
        for i in range(0, len(pending_rows), ANTIGRAVITY_MAX_ROWS_PER_CHUNK)
    ]
    last_conv_id = ""
    total_chunks = len(chunks)
    for c_idx, chunk in enumerate(chunks, start=1):
        to_process = list(chunk)
        attempt = 0
        while to_process:
            attempt += 1
            label = f"[{c_idx}/{total_chunks}]" if attempt == 1 else f"[{c_idx}/{total_chunks} 续跑#{attempt}]"
            conv_id, unfinished = _run_antigravity_chunk_once(
                job_id=job_id,
                chunk_rows=to_process,
                chunk_label=label,
                analysis_prompt=analysis_prompt,
                script_count=script_count,
                script_cols=script_cols,
                on_row_ready=on_row_ready,
                script_source=script_source,
            )
            last_conv_id = conv_id
            if not unfinished:
                break
            # Auto-continue as long as forward progress was made (or 1 retry even if 0 progress)
            progressed = len(unfinished) < len(to_process)
            if not progressed and attempt >= 2:
                missing_list = ", ".join(r["rid"] for r in unfinished)
                raise RuntimeError(
                    f"Antigravity 分批会话 {conv_id} {label} 结束，仍有未产出完整脚本的记录：{missing_list}"
                )
            log(f"Chunk {label} finished partial ({len(to_process) - len(unfinished)}/{len(to_process)}); auto-continuing {len(unfinished)} remaining rows...")
            to_process = unfinished
    return last_conv_id


def build_gemini_web_prompt(
    *,
    rid: str,
    has_video: bool,
    image_count: int,
    product_name: str,
    task_name: str,
    analysis_prompt: str,
    script_count: int,
    script_cols: list[str],
) -> str:
    user_req = analysis_prompt.strip() or (
        "严格保持产品参考图的外观、配色、材质与结构一致性，设计节奏清晰、可直接用于短视频生成的带货分镜脚本。"
    )
    media_desc = (
        f"已上传参考视频（请结合画面镜头、运镜节奏与原片音频/旁白综合拆解）及 {image_count} 张产品参考图。"
        if has_video
        else f"已上传 {image_count} 张产品参考图（无参考视频，请按产品图自主设计分镜）。"
    )
    return (
        f"【产品与任务】产品名称：{product_name}；任务名称：{task_name}。{media_desc}\n\n"
        f"【脚本要求】\n{user_req}\n\n"
        f"【输出格式（必须严格遵守）】\n"
        f"1. 生成恰好 {script_count} 份分镜脚本，分别对应列：{', '.join(script_cols)}。\n"
        f"2. 每份脚本包含简短【全局设定】与清晰的 `镜头1（0-4秒）`、`镜头2（4-8秒）`... 分镜（单镜时长 4-6 秒，不要在镜头标题后重复写第二个时长括号）。\n"
        f"3. 请直接输出一个严格合法的 ```json ... ``` 代码块（UTF-8，不要加注释），格式如下：\n"
        f"```json\n"
        f"{{\n"
        f"  \"summary\": \"一句话总结分镜与卖点\",\n"
        f"  \"scripts\": [\n"
        f"    {{\"index\": 1, \"column\": \"{script_cols[0]}\", \"text\": \"完整分镜脚本1文本...\"}}\n"
        f"  ]\n"
        f"}}\n"
        f"```\n"
        f"【任务编号：{rid}】"
    )


def _gemini_web_upload_files(page: Any, files: list[Path]) -> None:
    if not files:
        return
    file_strs = [str(p) for p in files if p.is_file()]
    if not file_strs:
        return
    plus_selectors = [
        'button[aria-label*="Open input menu"]',
        'button[aria-label*="Upload"]',
        'button[aria-label*="上传"]',
        'button[aria-label*="Add files"]',
        'button[aria-label*="添加文件"]',
        'button[aria-label*="Open upload file menu"]',
        'button[aria-label*="打开上传"]',
        'uploader button',
        'button.upload-card-button',
        'button:has(mat-icon:text-is("add"))',
    ]
    for _attempt in range(2):
        # Prefer multi-file input without accept="image/*" restriction so MP4 videos are accepted
        multi_input = page.locator('input[type="file"][multiple]').first
        if multi_input.count() > 0:
            try:
                multi_input.set_input_files(file_strs, timeout=15000)
                return
            except Exception:
                pass
        any_input = page.locator('input[type="file"]:not([accept="image/*"])').first
        if any_input.count() > 0:
            try:
                any_input.set_input_files(file_strs, timeout=15000)
                return
            except Exception:
                pass
        for sel in plus_selectors:
            btn = page.locator(sel).first
            if btn.count() > 0:
                try:
                    with page.expect_file_chooser(timeout=8000) as fc_info:
                        btn.click(timeout=5000)
                        time.sleep(0.5)
                        upload_item = page.locator(
                            '[role="menuitem"]:has-text("Upload"), [role="menuitem"]:has-text("上传"), button:has-text("Upload files"), button:has-text("上传文件"), [data-test-id*="upload"]'
                        ).first
                        if upload_item.count() > 0:
                            upload_item.click(timeout=4000)
                    fc_info.value.set_files(file_strs)
                    return
                except Exception:
                    continue
        time.sleep(2.0)
    raise RuntimeError("未能在 Gemini 网页版找到文件上传入口，请确认页面已登录且正常加载")


def _read_system_clipboard() -> str:
    try:
        if sys.platform == "darwin":
            p = subprocess.run(["pbpaste"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
            return p.stdout or ""
        if sys.platform == "win32":
            p = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
            return p.stdout or ""
        for cmd in (["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]):
            if shutil.which(cmd[0]):
                p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
                if p.returncode == 0:
                    return p.stdout or ""
    except Exception:
        pass
    return ""


def _gemini_web_copy_latest_response(page: Any) -> str:
    """Click the last 'Copy response' button to get raw Markdown/JSON without Tree-viewer UI noise."""
    try:
        btns = page.locator('button[aria-label="Copy response"], button[aria-label="复制回答"]')
        cnt = btns.count()
        if cnt > 0:
            target = btns.nth(cnt - 1)
            try:
                target.scroll_into_view_if_needed(timeout=3000)
            except Exception:
                pass
            target.click(timeout=5000)
            time.sleep(0.5)
            txt = _read_system_clipboard().strip()
            if txt:
                return txt
    except Exception as exc:
        log(f"Gemini Web copy response warning: {exc}")
    return ""


def _gemini_web_latest_response_text(page: Any, marker: str = "") -> tuple[int, str]:
    copy_cnt = 0
    try:
        copy_cnt = page.locator('button[aria-label="Copy response"], button[aria-label="复制回答"]').count()
    except Exception:
        pass
    for sel in ("model-response", "message-content", ".model-response-text", "[data-response-id]"):
        loc = page.locator(sel)
        cnt = loc.count()
        if cnt > 0:
            try:
                txt = loc.nth(cnt - 1).inner_text(timeout=3000) or ""
                return max(cnt, copy_cnt), txt.strip()
            except Exception:
                return max(cnt, copy_cnt), ""
    # New Gemini Web UI wraps conversation turns in <article>
    try:
        art = page.locator("article").last
        if art.count() > 0:
            full_txt = art.inner_text(timeout=3000) or ""
            if marker and marker in full_txt:
                after = full_txt.rsplit(marker, 1)[-1].strip()
                return copy_cnt, after
            return copy_cnt, full_txt.strip()
    except Exception:
        pass
    return copy_cnt, ""


def run_gemini_web_engine(
    *,
    job_id: str,
    gemini_web_url: str,
    pending_rows: list[dict[str, Any]],
    analysis_prompt: str,
    script_count: int,
    script_cols: list[str],
    on_row_ready: Any,
    script_source: str = "reference_video",
) -> None:
    url = (gemini_web_url or "").strip()
    if not url:
        raise RuntimeError("未配置 Gemini 网页对话链接，请先在「系统设置 → 飞书多维表格同步」中填写")
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except ImportError as exc:
        raise RuntimeError("本机桥接环境未安装 playwright，请运行 pip install playwright") from exc

    cdp_url = os.getenv("GEMINI_WEB_CDP_URL", "").strip()
    profile_dir = SYNC_DIR_DEFAULT / ".gemini_web_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = None
        context = None
        owns_context = False
        if cdp_url:
            log(f"Connecting to existing Chrome CDP for Gemini Web: {cdp_url}")
            browser = pw.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
        else:
            # Try default 9222 CDP first; if unavailable, launch persistent Chrome profile
            try:
                if httpx.get("http://127.0.0.1:9222/json/version", timeout=1.0, trust_env=False).status_code == 200:
                    browser = pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
                    context = browser.contexts[0] if browser.contexts else browser.new_context()
                    log("Connected to existing Chrome CDP on 127.0.0.1:9222 for Gemini Web")
            except Exception:
                browser = None
            if context is None:
                log(f"Launching persistent Chrome profile for Gemini Web: {profile_dir}")
                launch_kwargs: dict[str, Any] = {
                    "user_data_dir": str(profile_dir),
                    "headless": False,
                    "viewport": {"width": 1280, "height": 900},
                    "args": ["--disable-blink-features=AutomationControlled"],
                    "ignore_default_args": ["--enable-automation"],
                }
                try:
                    context = pw.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
                except Exception:
                    context = pw.chromium.launch_persistent_context(**launch_kwargs)
                owns_context = True

        try:
            target_base = url.split("?")[0].rstrip("/")
            page = next((p for p in context.pages if target_base in (p.url or "")), None)
            if page is None:
                page = context.new_page()
            page.bring_to_front()
            if target_base not in (page.url or ""):
                log(f"Navigating to fixed Gemini Web conversation: {url}")
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                time.sleep(3.0)

            def _is_logged_out() -> bool:
                cur = (page.url or "").lower()
                if "accounts.google.com" in cur:
                    return True
                try:
                    sign_in = page.locator(
                        'a[href*="accounts.google.com/ServiceLogin"], a:text-is("Sign in"), a:text-is("登录"), button:text-is("Sign in"), button:text-is("登录")'
                    )
                    if sign_in.count() > 0 and sign_in.first.is_visible():
                        return True
                except Exception:
                    pass
                return False

            # Wait up to 300s for user to complete Google Sign-In (Gemini shows a guest page instead of redirecting!)
            if _is_logged_out():
                log("Gemini Web is not signed in; waiting up to 300s for user login in Chrome window...")
                post_progress(
                    job_id,
                    status="analyzing",
                    current_stage="检测到 Gemini 网页版尚未登录，请在弹出的 Chrome 窗口中点击「登录 / Sign in」完成 Google 登录（等待中…）",
                    log="等待用户在 Chrome 窗口中登录 Google / Gemini 账号",
                )
                login_deadline = time.monotonic() + 300.0
                while _is_logged_out():
                    if time.monotonic() > login_deadline:
                        raise RuntimeError("等待 Google 登录超时（300秒），请在 Chrome 窗口登录后重试")
                    time.sleep(2.5)
                log("Gemini Web login detected! Navigating to fixed conversation URL...")
                time.sleep(2.0)
                if target_base not in (page.url or ""):
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                    time.sleep(3.0)

            editor_sel = 'div[role="textbox"][contenteditable="true"], div.ql-editor[contenteditable="true"], rich-textarea [contenteditable="true"], textarea[aria-label*="prompt"], textarea[aria-label*="输入"]'
            page.wait_for_selector(editor_sel, timeout=60000)

            for idx, row in enumerate(pending_rows, start=1):
                rid = row["rid"]
                product_name = row["product_name"]
                task_name = row["task_name"]
                video_local: Path | None = row.get("video_local")
                image_locals: list[Path] = list(row.get("image_locals") or [])
                out_json_path: Path = row["scripts_out_path"]
                use_video = bool(script_source == "reference_video" and video_local and video_local.is_file())

                post_progress(
                    job_id,
                    status="analyzing",
                    current_record_id=rid,
                    current_stage=f"Gemini 网页版固定对话正在分析第 {idx}/{len(pending_rows)} 条「{product_name}」…",
                    log=f"Gemini Web ({url}) 开始分析 {rid}（{product_name}）",
                )

                files_to_upload: list[Path] = []
                if use_video and video_local is not None:
                    files_to_upload.append(video_local)
                files_to_upload.extend(image_locals[:6])

                parsed_obj: dict[str, Any] | None = None
                final_text = ""
                for row_attempt in range(1, 3):
                    attempt_files = list(files_to_upload)
                    extra_video_md = ""
                    # On attempt 2, if raw MP4 triggered Gemini Web refusal, fall back to local storyboard.jpg + VIDEO.md
                    if row_attempt == 2 and use_video and video_local is not None:
                        try:
                            rea_fallback_dir = row.get("rea_out") or (row["rec_dir"] / "rea_out")
                            log(f"Gemini Web: falling back to storyboard.jpg + VIDEO.md for {rid} on attempt 3")
                            run_rea_video_decompose(video_local, rea_fallback_dir)
                            sb = rea_fallback_dir / "storyboard.jpg"
                            vmd = rea_fallback_dir / "VIDEO.md"
                            attempt_files = ([sb] if sb.is_file() else []) + image_locals[:6]
                            if vmd.is_file():
                                extra_video_md = "\n\n【参考视频本地拆解与旁白摘录】\n" + vmd.read_text(encoding="utf-8")[:2500]
                        except Exception as fb_exc:
                            log(f"Gemini Web storyboard fallback warning for {rid}: {fb_exc}")

                    if attempt_files:
                        log(f"Gemini Web: uploading {len(attempt_files)} file(s) for {rid} (attempt {row_attempt}): {[f.name for f in attempt_files]}")
                        _gemini_web_upload_files(page, attempt_files)
                        has_mp4 = any(f.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"} for f in attempt_files)
                        time.sleep(8.0 if has_mp4 else 2.5)

                    run_tag = f"{rid}-{job_id[-6:]}-a{row_attempt}"
                    marker = f"【任务编号：{run_tag}】"
                    prompt = build_gemini_web_prompt(
                        rid=run_tag,
                        has_video=use_video,
                        image_count=len(image_locals[:6]),
                        product_name=product_name,
                        task_name=task_name,
                        analysis_prompt=analysis_prompt + extra_video_md,
                        script_count=script_count,
                        script_cols=script_cols,
                    )

                    prev_count, prev_text = _gemini_web_latest_response_text(page, marker)
                    editor = page.locator(editor_sel).first
                    editor.click(timeout=10000)
                    # Clear any leftover draft text in the textbox before inserting prompt
                    page.keyboard.press("Meta+a" if sys.platform == "darwin" else "Control+a")
                    page.keyboard.press("Backspace")
                    time.sleep(0.2)
                    page.keyboard.insert_text(prompt)
                    log(f"Gemini Web: inserted prompt ({len(prompt)} chars) for {rid} (attempt {row_attempt}), waiting for Send button ready...")

                    send_sel = 'button[aria-label="Send message"], button[aria-label*="Send"], button[aria-label*="发送"], button.send-button'
                    send_deadline = time.monotonic() + 90.0
                    sent = False
                    while time.monotonic() < send_deadline:
                        send_btn = page.locator(send_sel).first
                        if send_btn.count() > 0 and send_btn.is_visible():
                            aria_dis = (send_btn.get_attribute("aria-disabled") or "").lower()
                            if not send_btn.is_disabled() and aria_dis != "true":
                                send_btn.click(timeout=10000)
                                sent = True
                                log(f"Gemini Web: clicked Send for {rid} (attempt {row_attempt})")
                                break
                        time.sleep(1.5)
                    if not sent:
                        page.keyboard.press("Enter")
                        log(f"Gemini Web: pressed Enter fallback for {rid} (attempt {row_attempt})")

                    # Wait for Gemini response to appear and stabilize
                    deadline = time.monotonic() + 300.0
                    last_dom_text = ""
                    final_text = ""
                    stable_since: float | None = None
                    parsed_obj = None
                    while time.monotonic() < deadline:
                        time.sleep(2.5)
                        cur_count, cur_text = _gemini_web_latest_response_text(page, marker)
                        stop_visible = page.locator(
                            'button[aria-label*="Stop"], button[aria-label*="停止"]'
                        ).count() > 0
                        if cur_count > prev_count or (cur_text and cur_text != prev_text):
                            if cur_text != last_dom_text:
                                last_dom_text = cur_text
                                stable_since = time.monotonic()
                            elif (not stop_visible) and stable_since and (time.monotonic() - stable_since >= 4.0):
                                copied = _gemini_web_copy_latest_response(page) if cur_count > prev_count else ""
                                final_text = copied or last_dom_text
                                if copied:
                                    log(f"Gemini Web: copied raw response ({len(copied)} chars) for {rid}")
                                parsed_obj = _extract_json_dict_from_text(final_text)
                                if parsed_obj and isinstance(parsed_obj.get("scripts"), list) and len(parsed_obj["scripts"]) >= script_count:
                                    break
                                if cur_count > prev_count and time.monotonic() - stable_since >= 6.0:
                                    break
                                if time.monotonic() - stable_since >= 12.0:
                                    break

                    if not final_text:
                        final_text = last_dom_text
                    if parsed_obj and isinstance(parsed_obj.get("scripts"), list) and len(parsed_obj["scripts"]) >= script_count:
                        break
                    log(f"Gemini Web: attempt {row_attempt} for {rid} returned non-JSON/refusal ({len(final_text)} chars): {final_text[:80]!r}")
                    if row_attempt < 3:
                        time.sleep(3.0)

                if not (parsed_obj and isinstance(parsed_obj.get("scripts"), list) and len(parsed_obj["scripts"]) >= script_count):
                    # Automatic fallback: prefer Antigravity (local daemon), then Codex
                    rea_fb_dir = row.get("rea_out") or (row["rec_dir"] / "rea_out")
                    if use_video and video_local is not None and not (rea_fb_dir / "breakdown.json").is_file():
                        run_rea_video_decompose(video_local, rea_fb_dir)
                    if check_antigravity_reachable():
                        log(f"Gemini Web refused {rid} after retries; falling back to local Antigravity engine for this row")
                        post_progress(
                            job_id,
                            status="analyzing",
                            current_record_id=rid,
                            current_stage=f"Gemini 网页版拒答「{product_name}」，自动切换本机 Antigravity 兜底生成脚本…",
                            log=f"行 {rid}（{product_name}）触发 Gemini 网页版拒答，自动切换本机 Antigravity 兜底",
                        )
                        fb_row = {**row, "rea_out": rea_fb_dir if use_video else None}
                        run_antigravity_batch_engine(
                            job_id=job_id,
                            pending_rows=[fb_row],
                            analysis_prompt=analysis_prompt,
                            script_count=script_count,
                            script_cols=script_cols,
                            on_row_ready=on_row_ready,
                            script_source=script_source,
                        )
                        continue
                    if find_codex_exe():
                        log(f"Gemini Web refused {rid} after retries; falling back to local Codex engine for this row")
                        post_progress(
                            job_id,
                            status="analyzing",
                            current_record_id=rid,
                            current_stage=f"Gemini 网页版拒答「{product_name}」，自动切换本机 Codex 兜底生成脚本…",
                            log=f"行 {rid}（{product_name}）触发 Gemini 网页版拒答，自动切换本机 Codex 兜底",
                        )
                        fb_prompt = (
                            build_agent_prompt_replicate(
                                video_path=video_local,
                                image_paths=image_locals,
                                rea_out_dir=rea_fb_dir if use_video else None,
                                output_json_path=out_json_path,
                                product_name=product_name,
                                task_name=task_name,
                                analysis_prompt=analysis_prompt,
                                script_count=script_count,
                                script_cols=script_cols,
                                engine="codex",
                            )
                            if use_video
                            else build_agent_prompt(
                                image_paths=image_locals,
                                output_json_path=out_json_path,
                                product_name=product_name,
                                task_name=task_name,
                                analysis_prompt=analysis_prompt,
                                script_count=script_count,
                                script_cols=script_cols,
                                engine="codex",
                            )
                        )
                        summary, scripts, _ = run_codex_engine(
                            fb_prompt, row["rec_dir"], out_json_path, script_cols, thread_id=None
                        )
                        on_row_ready(row, summary, scripts)
                        continue
                    if not final_text:
                        raise RuntimeError(f"Gemini 网页版未返回内容（{rid} / {product_name}）")
                summary, scripts = parse_scripts_output(out_json_path, final_text, script_cols, raw_obj=parsed_obj)
                out_json_path.write_text(
                    json.dumps({"summary": summary, "scripts": scripts}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                on_row_ready(row, summary, scripts)
        finally:
            if owns_context and context is not None:
                try:
                    context.close()
                except Exception:
                    pass


def run_antigravity_engine(prompt: str, work_dir: Path, output_json_path: Path, script_cols: list[str], title: str) -> tuple[str, list[dict[str, Any]]]:
    """Single-record backwards-compatible wrapper."""
    result_box: list[tuple[str, list[dict[str, Any]]]] = []
    row = {
        "rid": work_dir.name,
        "product_name": title,
        "task_name": title,
        "video_local": work_dir / "reference_video.mp4",
        "image_locals": [],
        "scripts_out_path": output_json_path,
    }
    run_antigravity_batch_engine(
        job_id=work_dir.name,
        pending_rows=[row],
        analysis_prompt=prompt,
        script_count=len(script_cols),
        script_cols=script_cols,
        on_row_ready=lambda _r, s, sc: result_box.append((s, sc)),
    )
    return result_box[0]


_TUNNEL = SSHTunnel()


def video2_post(
    path: str,
    *,
    json_body: Any = None,
    data: dict[str, Any] | None = None,
    file_specs: list[tuple[str, Path, str]] | None = None,
    timeout: float = 60.0,
    retries: int = 4,
) -> httpx.Response:
    url = f"{VIDEO2_API_URL}{path}"
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        opened_handles = []
        try:
            multipart_files = None
            if file_specs is not None:
                multipart_files = []
                for field_name, file_path, mime in file_specs:
                    fh = file_path.open("rb")
                    opened_handles.append(fh)
                    remote_name = file_path.name
                    if field_name == "images":
                        remote_name = (data or {}).get(f"upload_name_{file_path.name}", remote_name)
                    multipart_files.append((field_name, (remote_name, fh, mime)))
            return httpx.post(url, json=json_body, data=data, files=multipart_files, timeout=timeout)
        except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteError, httpx.TimeoutException) as exc:
            last_exc = exc
            log(f"video_2 POST {path} attempt {attempt}/{retries} hit {type(exc).__name__}; ensuring SSH tunnel...")
            _TUNNEL.ensure()
            time.sleep(min(2 * attempt, 6))
        finally:
            for fh in opened_handles:
                try:
                    fh.close()
                except Exception:
                    pass
    raise RuntimeError(f"连接 video_2 失败 ({path}): {last_exc}")


def post_progress(job_id: str, **kwargs: Any) -> dict[str, Any]:
    try:
        res = video2_post(f"/api/feishu/bridge/sync/{job_id}/progress", json_body=kwargs, timeout=15.0, retries=3)
        if hasattr(res, "json"):
            parsed = res.json()
            return parsed if isinstance(parsed, dict) else {}
        return res if isinstance(res, dict) else {}
    except Exception as exc:
        log(f"Progress update warning: {exc}")
        return {}


class SyncCheckpoint:
    """Persistent atomic checkpoint for sync jobs (survives bridge crashes, disconnects, and Codex timeouts)."""

    def __init__(self, sync_root: Path, job_id: str) -> None:
        self.path = sync_root / "work" / safe_name(job_id, "job") / "checkpoint.json"
        self.data: dict[str, Any] = {"job_id": job_id, "codex_thread_id": None, "antigravity_conv_id": None, "records": {}}
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
                    if not isinstance(self.data.get("records"), dict):
                        self.data["records"] = {}
            except Exception:
                pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def set_codex_thread(self, tid: str | None) -> None:
        if tid and tid != self.data.get("codex_thread_id"):
            self.data["codex_thread_id"] = tid
            self.save()

    def get_codex_thread(self) -> str | None:
        tid = self.data.get("codex_thread_id")
        return str(tid).strip() if tid else None

    def mark_stage(self, rid: str, stage: str) -> None:
        rec_state = self.data["records"].setdefault(rid, {})
        rec_state[stage] = True
        rec_state["updated_at"] = datetime.now().isoformat()
        self.save()

    def has_stage(self, rid: str, stage: str) -> bool:
        return bool((self.data["records"].get(rid) or {}).get(stage))


def process_sync_job(claimed: dict[str, Any]) -> None:
    job = claimed["job"]
    job_id = job["id"]
    cfg = job["config"]
    token = claimed["tenant_access_token"]
    api_base = claimed.get("api_base_url") or "https://open.feishu.cn"
    app_token = cfg["app_token"]
    table_id = cfg["table_id"]
    view_id = cfg.get("view_id") or ""
    engine = (job.get("engine") or cfg.get("analysis_engine") or "codex").lower()
    script_count = int(cfg.get("script_count") or 5)
    analysis_prompt = str(cfg.get("analysis_prompt") or "")
    force_rerun = bool(job.get("force_rerun"))
    script_source = "reference_video" if str(cfg.get("script_source") or "") == "reference_video" else "product_images"
    sync_root = Path(cfg.get("local_sync_dir") or str(SYNC_DIR_DEFAULT)).resolve()
    sync_root.mkdir(parents=True, exist_ok=True)
    checkpoint = SyncCheckpoint(sync_root, job_id)

    stop_sync_hb = threading.Event()

    def _sync_hb_loop() -> None:
        while not stop_sync_hb.wait(45.0):
            try:
                post_progress(job_id)
            except Exception:
                pass

    hb_thread = threading.Thread(target=_sync_hb_loop, name=f"sync-hb-{job_id[-6:]}", daemon=True)
    hb_thread.start()

    try:
        post_progress(job_id, status="downloading", current_stage="正在读取飞书多维表格字段并校验脚本列…", log="连接飞书多维表格，检查列结构")
        fields = feishu_list_fields(api_base, token, app_token, table_id, view_id)
        cols = resolve_columns(fields, cfg)
        script_cols = feishu_ensure_script_columns(api_base, token, app_token, table_id, view_id, cols["col_script_start"], script_count)
        records = feishu_list_records(api_base, token, app_token, table_id, view_id)
        post_progress(
            job_id,
            status="downloading",
            total_records=len(records),
            processed_records=0,
            current_stage=f"共读取 {len(records)} 条飞书记录，脚本列：{', '.join(script_cols)}",
            log=f"已确认脚本列 {', '.join(script_cols)}；共 {len(records)} 行记录",
        )

        processed = 0
        pending_rows: list[dict[str, Any]] = []

        def _refresh_feishu_token() -> str:
            nonlocal token
            dto = post_progress(job_id, refresh_token=True)
            fresh = str(dto.get("tenant_access_token") or "").strip()
            if fresh:
                token = fresh
                log("Refreshed Feishu tenant_access_token from video_2 server.")
            return token

        def _writeback_row(row: dict[str, Any], summary: str, scripts: list[dict[str, Any]], engine_used: str | None = None) -> None:
            nonlocal processed, token
            rid_w = row["rid"]
            prod_w = row["product_name"]
            task_w = row["task_name"]
            post_progress(
                job_id,
                status="writing_feishu",
                current_record_id=rid_w,
                current_stage=f"回写 {len(scripts)} 份脚本到飞书「{prod_w}」…",
                log=f"正在回写飞书列（{rid_w}）：{', '.join(s['column'] for s in scripts)}",
            )
            update_fields = {s["column"]: s["text"] for s in scripts}
            try:
                feishu_update_record(api_base, token, app_token, table_id, rid_w, update_fields)
            except Exception as exc:
                if any(code in str(exc) for code in ("99991663", "99991661", "99991664", "Invalid access token")):
                    _refresh_feishu_token()
                    feishu_update_record(api_base, token, app_token, table_id, rid_w, update_fields)
                else:
                    raise
            checkpoint.mark_stage(rid_w, "feishu_written")
            _normalize_scripts_into_remote_cache(scripts, job_id=job_id)
            video2_post(
                f"/api/feishu/bridge/sync/{job_id}/record-complete",
                json_body={
                    "feishu_record_id": rid_w,
                    "product_name": prod_w,
                    "task_name": task_w,
                    "scripts": scripts,
                    "analysis_summary": summary,
                    "engine_used": engine_used or engine,
                    "sync_status": "written_back",
                },
                timeout=30.0,
                retries=4,
            )
            checkpoint.mark_stage(rid_w, "server_ack")
            processed += 1
            post_progress(job_id, processed_records=processed, log=f"已完成行 {rid_w}（{prod_w}），{len(scripts)} 份脚本已回写飞书")

        # Phase 1: Download & upload all media, reuse finished rows
        for rec in records:
            rid = str(rec.get("record_id") or "")
            if checkpoint.has_stage(rid, "server_ack") and not force_rerun:
                processed += 1
                post_progress(job_id, processed_records=processed, log=f"断点续传跳过已完成行 {rid}")
                continue
            fdict = rec.get("fields") or {}
            product_name = extract_cell_text(fdict.get(cols["col_product_name"])) or f"产品_{rid[-6:]}"
            task_name = extract_cell_text(fdict.get(cols["col_task_name"])) or product_name
            video_atts = extract_attachments(fdict.get(cols["col_reference_video"]))
            image_atts = extract_attachments(fdict.get(cols["col_reference_image"]))

            if not video_atts and not image_atts:
                processed += 1
                post_progress(job_id, processed_records=processed, log=f"跳过空附件行 {rid} ({product_name})")
                continue

            rec_dir = sync_root / f"{safe_name(product_name, 'product')}_{rid}"
            rec_dir.mkdir(parents=True, exist_ok=True)

            # 1. Download video & images to E:\feishu_sync\...
            post_progress(
                job_id,
                status="downloading",
                current_record_id=rid,
                current_stage=f"下载「{product_name} / {task_name}」素材至 {rec_dir}",
                log=f"下载行 {rid}（{product_name}）：视频 {len(video_atts)} 个，参考图 {len(image_atts)} 张",
            )
            video_local: Path | None = None
            if video_atts:
                att = video_atts[0]
                ext = Path(att["name"]).suffix or ".mp4"
                video_local = feishu_download_media(api_base, token, att["file_token"], rec_dir / f"reference_video{ext}", expected_size=att.get("size", 0))

            image_locals: list[Path] = []
            for idx, att in enumerate(image_atts, start=1):
                ext = Path(att["name"]).suffix or ".png"
                img_path = feishu_download_media(api_base, token, att["file_token"], rec_dir / f"ref_img_{idx:02d}{ext}", expected_size=att.get("size", 0))
                image_locals.append(img_path)

            # 2. Upload media to vast.ai video_2 so one-click video generation can use them immediately
            already_decomposed = bool(video_local and (rec_dir / "rea_out" / "breakdown.json").is_file() and not image_locals)
            if not (checkpoint.has_stage(rid, "media_uploaded") or (already_decomposed and not force_rerun)):
                file_specs: list[tuple[str, Path, str]] = []
                if video_local and video_local.is_file():
                    file_specs.append(("video", video_local, "video/mp4"))
                for img_p in image_locals:
                    file_specs.append(("images", img_p, "application/octet-stream"))
                up_resp = video2_post(
                    f"/api/feishu/bridge/sync/{job_id}/upload-media",
                    data={
                        "feishu_record_id": rid,
                        "product_name": product_name,
                        "task_name": task_name,
                        "local_video_path": str(video_local) if video_local else "",
                        "local_image_paths_json": json.dumps([str(p) for p in image_locals], ensure_ascii=False),
                        **{f"upload_name_{p.name}": _image_role_filename(p, att["name"])
                           for p, att in zip(image_locals, image_atts)},
                    },
                    file_specs=file_specs,
                    timeout=300.0,
                    retries=4,
                )
                if up_resp.status_code != 200:
                    raise RuntimeError(f"上传素材到 video_2 失败: HTTP {up_resp.status_code} {up_resp.text[:300]}")
                checkpoint.mark_stage(rid, "media_uploaded")

            # 3. Check existing scripts in Feishu
            existing_scripts = []
            for idx, col in enumerate(script_cols, start=1):
                txt = extract_cell_text(fdict.get(col))
                if txt:
                    existing_scripts.append({"index": idx, "column": col, "text": txt})

            if len(existing_scripts) >= script_count and not force_rerun:
                _normalize_scripts_into_remote_cache(existing_scripts, job_id=job_id)
                video2_post(
                    f"/api/feishu/bridge/sync/{job_id}/record-complete",
                    json_body={
                        "feishu_record_id": rid,
                        "product_name": product_name,
                        "task_name": task_name,
                        "scripts": existing_scripts,
                        "engine_used": "existing",
                        "sync_status": "written_back",
                    },
                    timeout=30.0,
                    retries=4,
                )
                processed += 1
                post_progress(job_id, processed_records=processed, log=f"行 {rid}（{product_name}）飞书已有 {len(existing_scripts)} 份脚本，已复用")
                continue

            if not image_locals and not (script_source == "reference_video" and video_local):
                processed += 1
                post_progress(job_id, processed_records=processed, log=f"行 {rid}（{product_name}）缺少产品参考图，跳过（同步脚本仅依据产品参考图设计）")
                continue

            # 4. Reuse cached local scripts_out.json if complete (unless force_rerun)
            scripts_out_path = rec_dir / ("scripts_out_replicate.json" if script_source == "reference_video" else "scripts_out.json")
            row_info = {
                "rid": rid,
                "product_name": product_name,
                "task_name": task_name,
                "rec_dir": rec_dir,
                "video_local": video_local,
                "image_locals": image_locals,
                "rea_out": (rec_dir / "rea_out") if (video_local and script_source == "reference_video") else None,
                "scripts_out_path": scripts_out_path,
            }
            if scripts_out_path.is_file() and not force_rerun:
                try:
                    summary, scripts = parse_scripts_output(scripts_out_path, "", script_cols)
                    if len(scripts) >= script_count:
                        log(f"Reusing cached local {scripts_out_path} ({len(scripts)} scripts) for {rid}")
                        _writeback_row(row_info, summary, scripts)
                        continue
                except Exception:
                    pass

            if script_source == "reference_video" and video_local is not None and engine != "gemini_web":
                post_progress(
                    job_id,
                    status="analyzing",
                    current_record_id=rid,
                    current_stage=f"正在预拆解「{product_name}」参考视频（rea-video decompose）…",
                    log=f"启动 rea-video decompose ({rid} / {video_local.name})",
                )
                rea_out = row_info["rea_out"]
                assert rea_out is not None
                if not (rea_out / "breakdown.json").is_file() or force_rerun:
                    run_rea_video_decompose(video_local, rea_out)
            else:
                post_progress(
                    job_id,
                    status="analyzing",
                    current_record_id=rid,
                    current_stage=f"准备由 AI 根据 {len(image_locals)} 张产品图自主设计「{product_name}」分镜脚本…",
                    log=f"行 {rid}（{product_name}）按产品图自主设计分镜（产品图 {len(image_locals)} 张；单动作参考视频：{'已入库' if video_local else '无'}）",
                )
            pending_rows.append(row_info)
            if engine == "antigravity" and len(pending_rows) >= ANTIGRAVITY_MAX_ROWS_PER_CHUNK:
                run_antigravity_batch_engine(
                    job_id=job_id,
                    pending_rows=list(pending_rows),
                    analysis_prompt=analysis_prompt,
                    script_count=script_count,
                    script_cols=script_cols,
                    on_row_ready=lambda r, s, sc: _writeback_row(r, s, sc, engine_used="antigravity"),
                    script_source=script_source,
                )
                pending_rows.clear()

        # Phase 2: Generate scripts for ALL pending rows using ONE fixed conversation for this batch
        if pending_rows:
            if engine == "antigravity":
                run_antigravity_batch_engine(
                    job_id=job_id,
                    pending_rows=pending_rows,
                    analysis_prompt=analysis_prompt,
                    script_count=script_count,
                    script_cols=script_cols,
                    on_row_ready=lambda row, summary, scripts: _writeback_row(row, summary, scripts, engine_used="antigravity"),
                    script_source=script_source,
                )
            elif engine == "gemini_web":
                run_gemini_web_engine(
                    job_id=job_id,
                    gemini_web_url=str(cfg.get("gemini_web_url") or "").strip(),
                    pending_rows=pending_rows,
                    analysis_prompt=analysis_prompt,
                    script_count=script_count,
                    script_cols=script_cols,
                    on_row_ready=lambda row, summary, scripts: _writeback_row(row, summary, scripts, engine_used="gemini_web"),
                    script_source=script_source,
                )
            else:
                batch_codex_thread_id: str | None = checkpoint.get_codex_thread()
                for idx, row in enumerate(pending_rows, start=1):
                    rid = row["rid"]
                    product_name = row["product_name"]
                    task_name = row["task_name"]
                    stage_note = (
                        f"复用固定 Codex 会话（{batch_codex_thread_id[:8]}）解析第 {idx}/{len(pending_rows)} 条「{product_name}」…"
                        if batch_codex_thread_id
                        else f"启动固定 Codex 会话解析第 {idx}/{len(pending_rows)} 条「{product_name}」…"
                    )
                    post_progress(
                        job_id,
                        status="analyzing",
                        current_record_id=rid,
                        current_stage=stage_note,
                        log=stage_note,
                    )
                    if script_source == "reference_video" and row.get("video_local"):
                        prompt = build_agent_prompt_replicate(
                            video_path=row["video_local"],
                            image_paths=row["image_locals"],
                            rea_out_dir=row["rea_out"],
                            output_json_path=row["scripts_out_path"],
                            product_name=product_name,
                            task_name=task_name,
                            analysis_prompt=analysis_prompt,
                            script_count=script_count,
                            script_cols=script_cols,
                            engine="codex",
                        )
                    else:
                        prompt = build_agent_prompt(
                            image_paths=row["image_locals"],
                            output_json_path=row["scripts_out_path"],
                            product_name=product_name,
                            task_name=task_name,
                            analysis_prompt=analysis_prompt,
                            script_count=script_count,
                            script_cols=script_cols,
                            engine="codex",
                            has_action_video=bool(row.get("video_local")),
                        )
                    summary, scripts, new_tid = run_codex_engine(
                        prompt,
                        row["rec_dir"],
                        row["scripts_out_path"],
                        script_cols,
                        session_root=sync_root,
                        thread_id=batch_codex_thread_id,
                        image_paths=row["image_locals"],
                    )
                    if new_tid:
                        if not batch_codex_thread_id:
                            post_progress(
                                job_id,
                                log=f"本批次固定使用单个 Codex 会话：{new_tid}（已落盘 checkpoint.json）",
                            )
                        batch_codex_thread_id = new_tid
                        checkpoint.set_codex_thread(new_tid)
                    checkpoint.mark_stage(rid, "scripts_ready")
                    _writeback_row(row, summary, scripts, engine_used="codex")

        video2_post(
            f"/api/feishu/bridge/sync/{job_id}/complete",
            json_body={"ok": True, "processed_records": processed, "total_records": len(records), "log": f"同步全部完成，共处理 {processed} 条记录"},
            timeout=30.0,
            retries=4,
        )
    except Exception as exc:
        log(f"Sync job {job_id} error: {exc}")
        try:
            video2_post(
                f"/api/feishu/bridge/sync/{job_id}/complete",
                json_body={"ok": False, "error_message": str(exc)[:1000], "log": f"错误：{exc}"},
                timeout=30.0,
                retries=4,
            )
        except Exception as report_exc:
            log(f"Failed reporting sync error for {job_id}: {report_exc}")
    finally:
        stop_sync_hb.set()


def _file_sha256_hex(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_mp4_integrity(path: Path) -> tuple[bool, str]:
    """Verify downloaded MP4 container & tail frame decodability so corrupt streams never archive."""
    if not path.is_file() or path.stat().st_size < 4096:
        return False, "file missing or < 4KB"
    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin:
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin, "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=codec_name,width,height",
                    "-show_entries", "format=duration",
                    "-of", "json",
                    str(path),
                ],
                capture_output=True, text=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0:
                return False, f"ffprobe error: {(proc.stderr or '').strip()[:160]}"
            info = json.loads(proc.stdout or "{}")
            dur = float((info.get("format") or {}).get("duration") or 0.0)
            if not (info.get("streams")) or dur <= 0.2:
                return False, "missing video stream or zero duration"
        except Exception as exc:
            return False, f"ffprobe exception: {exc}"
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        try:
            # Fast tail-window decode check catches truncated/corrupted NAL units near end of file
            proc = subprocess.run(
                [ffmpeg_bin, "-nostdin", "-v", "error", "-sseof", "-4", "-i", str(path), "-f", "null", "-"],
                capture_output=True, text=True, timeout=25,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0 or "Invalid NAL unit size" in (proc.stderr or ""):
                return False, f"tail decode corrupt: {(proc.stderr or '').strip()[:160]}"
        except Exception:
            pass
    return True, "ok"


def process_download_batch(manifest: dict[str, Any]) -> None:
    import hashlib
    batch_id = manifest["batch_id"]
    archive_root = Path(manifest.get("archive_dir") or str(ARCHIVE_DIR_DEFAULT))
    archive_root.mkdir(parents=True, exist_ok=True)
    items = manifest.get("items") or []
    if not items:
        return
    log(f"Auto-downloading {len(items)} completed video(s) for batch {batch_id} -> {archive_root}")

    archived_paths: dict[str, str] = {}
    errors: list[str] = []
    try:
        for item in items:
            item_id = item["item_id"]
            product_folder = safe_name(item.get("product_folder") or item.get("product_name") or "未命名产品", "未命名产品")
            filename = safe_name(item.get("filename") or f"{item_id}.mp4", f"{item_id}.mp4")
            if not Path(filename).suffix:
                filename += ".mp4"
            url = f"{VIDEO2_API_URL}{item['download_url']}"

            target_dir = archive_root / product_folder
            target_dir.mkdir(parents=True, exist_ok=True)
            tmp_download = target_dir / f".downloading_{item_id}_{filename}"

            downloaded_ok = False
            actual_sha = ""
            last_err = ""
            for attempt in range(1, 4):
                try:
                    _TUNNEL.ensure()
                    with httpx.Client(timeout=httpx.Timeout(300.0, connect=20.0), follow_redirects=True) as client:
                        with client.stream("GET", url) as resp:
                            if resp.status_code != 200:
                                last_err = f"HTTP {resp.status_code}"
                                if resp.status_code < 500:
                                    break
                                time.sleep(2 * attempt)
                                continue
                            expected_len = int(resp.headers.get("content-length") or 0)
                            expected_sha = str(
                                resp.headers.get("x-content-sha256") or item.get("sha256") or ""
                            ).strip().lower()
                            written = 0
                            hasher = hashlib.sha256()
                            with tmp_download.open("wb") as fh:
                                for chunk in resp.iter_bytes(262144):
                                    if chunk:
                                        fh.write(chunk)
                                        hasher.update(chunk)
                                        written += len(chunk)
                            if written <= 0 or (expected_len > 0 and written != expected_len):
                                last_err = f"incomplete download ({written}/{expected_len} bytes)"
                                tmp_download.unlink(missing_ok=True)
                                time.sleep(2 * attempt)
                                continue
                            actual_sha = hasher.hexdigest().lower()
                            if expected_sha and actual_sha != expected_sha:
                                last_err = f"sha256 mismatch ({actual_sha[:12]} != {expected_sha[:12]})"
                                tmp_download.unlink(missing_ok=True)
                                time.sleep(2 * attempt)
                                continue
                            valid_mp4, reason = _verify_mp4_integrity(tmp_download)
                            if not valid_mp4:
                                last_err = f"corrupt mp4 ({reason})"
                                tmp_download.unlink(missing_ok=True)
                                time.sleep(2 * attempt)
                                continue
                            downloaded_ok = True
                            break
                except Exception as exc:
                    last_err = f"{type(exc).__name__}: {exc}"
                    tmp_download.unlink(missing_ok=True)
                    log(f"Download {item_id} attempt {attempt}/3 failed: {last_err}")
                    _TUNNEL.ensure()
                    time.sleep(min(3 * attempt, 9))

            if not downloaded_ok:
                errors.append(f"{item_id}: {last_err}")
                continue

            # Move atomically into E:\vast视频\<产品名称>\<filename>
            target_path = target_dir / filename
            if target_path.exists():
                existing_sha = _file_sha256_hex(target_path).lower()
                existing_valid, _ = _verify_mp4_integrity(target_path)
                if actual_sha and existing_sha == actual_sha and existing_valid:
                    tmp_download.unlink(missing_ok=True)
                elif not existing_valid:
                    # Existing file on disk was corrupted; replace atomically in-place
                    os.replace(str(tmp_download), str(target_path))
                else:
                    stem = target_path.stem
                    suffix = target_path.suffix
                    counter = 2
                    while target_path.exists():
                        target_path = target_dir / f"{stem}_{counter}{suffix}"
                        counter += 1
                    shutil.move(str(tmp_download), str(target_path))
            else:
                shutil.move(str(tmp_download), str(target_path))

            archived_paths[item_id] = str(target_path)
            size_mb = target_path.stat().st_size / (1024 * 1024)
            log(f"Archived -> {target_path} ({size_mb:.1f} MB)")

            # Enqueue non-blocking out-of-band VLM QA (0ms block on download or GPU queue)
            enqueue_async_vlm_qa(
                queue_item_id=item_id,
                video_path=target_path,
                archive_root=archive_root,
                product_folder=product_folder,
            )

            # Report each completed item immediately so DB & UI update in real time
            try:
                video2_post(
                    f"/api/feishu/bridge/download/{batch_id}/complete",
                    json_body={
                        "ok": True,
                        "partial": True,
                        "archive_dir": str(archive_root),
                        "archived_count": 1,
                        "archived_paths": {item_id: str(target_path)},
                    },
                    timeout=30.0,
                    retries=4,
                )
            except Exception as report_exc:
                log(f"Per-item archive report warning for {item_id}: {report_exc}")

        video2_post(
            f"/api/feishu/bridge/download/{batch_id}/complete",
            json_body={
                "ok": len(errors) == 0 and len(archived_paths) > 0,
                "partial": False,
                "archive_dir": str(archive_root),
                "archived_count": len(archived_paths),
                "archived_paths": archived_paths,
                "error_message": "; ".join(errors) if errors else None,
            },
            timeout=30.0,
            retries=4,
        )
    except Exception as exc:
        log(f"Batch download {batch_id} failed: {exc}")
        try:
            video2_post(
                f"/api/feishu/bridge/download/{batch_id}/complete",
                json_body={"ok": False, "partial": False, "archived_paths": archived_paths, "error_message": str(exc)[:1000]},
                timeout=30.0,
                retries=4,
            )
        except Exception as report_exc:
            log(f"Failed reporting download error for {batch_id}: {report_exc}")


_QA_QUEUE: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=200)
_QA_WORKER_STARTED = False


class _SyncNormalizerCircuitBreaker:
    """3-failure, 60s cooldown circuit breaker with half-open probe for sync-time LLM script normalization."""

    def __init__(self, failure_threshold: int = 3, open_seconds: float = 60.0) -> None:
        self.failure_threshold = failure_threshold
        self.open_seconds = open_seconds
        self._failures = 0
        self._opened_until = 0.0

    def allow(self) -> bool:
        return time.monotonic() >= self._opened_until

    def record_success(self) -> None:
        self._failures = 0
        self._opened_until = 0.0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._opened_until = time.monotonic() + self.open_seconds
            self._failures = 0


_NORM_BREAKER = _SyncNormalizerCircuitBreaker(failure_threshold=3, open_seconds=60.0)


def _extract_json_obj_safe(raw_content: str) -> dict[str, Any] | None:
    txt = (raw_content or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt).strip()
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", txt)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _normalize_scripts_into_remote_cache(scripts: list[dict[str, Any]], *, job_id: str | None = None) -> None:
    """Pre-normalize unknown-format scripts via Windows DashScope and persist verified snapshots to Vast SQLite.

    - Standard/cached scripts skip LLM in ~1ms (needs_llm=False).
    - Bounded per-script budget: connect=5s, read=25s, max_attempts=2, 3-failure 60s circuit breaker.
    - Single-script failures are logged and isolated; never blocks syncing remaining scripts.
    """
    if not scripts:
        return
    cfg = _load_vlm_qa_config()
    norm_model = os.getenv("SCRIPT_NORMALIZER_MODEL", "").strip()
    if not norm_model and cfg:
        norm_model = "qwen-plus" if "dashscope" in cfg["api_url"].lower() else cfg["model"]

    for item in scripts:
        raw_text = str(item.get("text") or "").strip()
        col_label = str(item.get("column") or f"脚本{item.get('index', '?')}")
        if not raw_text:
            continue
        try:
            prep_resp = video2_post(
                "/api/feishu/bridge/script-parse-prepare",
                json_body={"raw_text": raw_text},
                timeout=15.0,
                retries=2,
            )
            if prep_resp.status_code != 200:
                continue
            prep = prep_resp.json()
            if not prep.get("needs_llm"):
                continue

            if not cfg or not cfg.get("api_key"):
                log(f"[script-norm] {col_label} needs LLM normalization but DashScope config missing; leaving for preflight guard")
                continue
            if not _NORM_BREAKER.allow():
                log(f"[script-norm] Circuit breaker open; skipping LLM normalization for {col_label}")
                continue

            messages = prep.get("messages") or []
            if not messages:
                continue

            endpoint = cfg["api_url"]
            if not endpoint.endswith("/chat/completions"):
                endpoint = f"{endpoint}/chat/completions"
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {cfg['api_key']}"}
            body: dict[str, Any] = {
                "model": norm_model,
                "messages": messages,
                "temperature": 0.0,
                "max_tokens": 1200,
                "enable_thinking": False,
                "response_format": {"type": "json_object"},
            }
            timeout = httpx.Timeout(connect=5.0, read=25.0, write=10.0, pool=5.0)

            plan: dict[str, Any] | None = None
            last_err: Exception | None = None
            for attempt in range(1, 3):
                try:
                    with httpx.Client(timeout=timeout) as client:
                        resp = client.post(endpoint, json=body, headers=headers)
                    if resp.status_code >= 400:
                        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                    content = str(resp.json()["choices"][0]["message"]["content"] or "")
                    plan = _extract_json_obj_safe(content)
                    if not isinstance(plan, dict):
                        raise RuntimeError("LLM returned non-JSON plan")
                    _NORM_BREAKER.record_success()
                    break
                except Exception as exc:
                    last_err = exc
                    log(f"[script-norm] {col_label} attempt {attempt}/2 failed: {exc}")
                    if attempt >= 2:
                        _NORM_BREAKER.record_failure()

            if not plan:
                if job_id:
                    post_progress(job_id, log=f"⚠ {col_label} AI结构归一化失败（已隔离不影响其余脚本）：{last_err}")
                continue

            save_resp = video2_post(
                "/api/feishu/bridge/script-parse-cache",
                json_body={"raw_text": raw_text, "plan": plan, "model_id": norm_model},
                timeout=20.0,
                retries=2,
            )
            if save_resp.status_code == 200:
                saved = save_resp.json()
                msg = f"{col_label} 已通过 AI 原子块归一化校验并持久化缓存（{saved.get('shot_count')} 镜 / {saved.get('total_duration_seconds')}s）"
                log(f"[script-norm] {msg}")
                if job_id:
                    post_progress(job_id, log=msg)
            else:
                log(f"[script-norm] {col_label} server validation rejected plan: HTTP {save_resp.status_code} {save_resp.text[:220]}")
                if job_id:
                    post_progress(job_id, log=f"⚠ {col_label} 归一化校验未通过（已隔离）：{save_resp.text[:140]}")
        except Exception as exc:
            log(f"[script-norm] {col_label} unexpected error (isolated): {exc}")



def _load_vlm_qa_config() -> dict[str, Any] | None:
    api_url = os.getenv("VLM_QA_API_URL", "").strip()
    api_key = os.getenv("VLM_QA_API_KEY", "").strip()
    model = os.getenv("VLM_QA_MODEL", "").strip()
    timeout_seconds = float(os.getenv("VLM_QA_TIMEOUT_SECONDS", str(VLM_QA_TIMEOUT_SECONDS)) or VLM_QA_TIMEOUT_SECONDS)
    enable_thinking: bool | None = None
    if not api_url and VLM_QA_CONFIG_FILE.is_file():
        try:
            data = json.loads(VLM_QA_CONFIG_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and data.get("enabled", True):
                api_url = str(data.get("api_url") or "").strip()
                api_key = str(data.get("api_key") or "").strip()
                model = str(data.get("model") or "").strip()
                if data.get("timeout_seconds") is not None:
                    timeout_seconds = float(data["timeout_seconds"])
                if "enable_thinking" in data and data["enable_thinking"] is not None:
                    enable_thinking = bool(data["enable_thinking"])
        except Exception:
            return None
    if not api_url or not model:
        return None
    timeout_seconds = max(5.0, min(120.0, timeout_seconds))
    if enable_thinking is None and ("dashscope" in api_url.lower() or "qwen" in model.lower()):
        enable_thinking = False
    return {
        "api_url": api_url.rstrip("/"),
        "api_key": api_key,
        "model": model,
        "timeout_seconds": timeout_seconds,
        "enable_thinking": enable_thinking,
    }


def _probe_video_duration_seconds(video_path: Path) -> float:
    ffprobe_bin = shutil.which("ffprobe", path=build_tool_env().get("PATH"))
    if not ffprobe_bin or not video_path.is_file():
        return 0.0
    try:
        proc = subprocess.run(
            [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            env=build_tool_env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return max(0.0, float(proc.stdout.strip()))
    except Exception:
        pass
    return 0.0


def _extract_qa_contact_sheet(video_path: Path, out_jpg: Path) -> bool:
    ffmpeg_bin = shutil.which("ffmpeg", path=build_tool_env().get("PATH"))
    if not ffmpeg_bin or not video_path.is_file():
        return False
    duration = _probe_video_duration_seconds(video_path)
    # Twelve uniformly spaced frames. Keep timestamps aligned with _qa_timeline.
    if duration > 1.5:
        fps_expr = f"fps={12.0 / duration:.8f}"
    else:
        fps_expr = "fps=1/3"
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin, "-nostdin", "-y", "-v", "error", "-i", str(video_path),
                "-vf", f"{fps_expr},scale=320:-1,tile=4x3",
                "-frames:v", "1", "-q:v", "4", str(out_jpg),
            ],
            env=build_tool_env(),
            capture_output=True,
            timeout=25,
        )
        return proc.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 1024
    except Exception:
        return False


def _fetch_product_ref_sheet_b64(item_id: str) -> str | None:
    try:
        resp = httpx.get(
            f"{VIDEO2_API_URL}/api/feishu/bridge/item/{item_id}/product-ref-sheet",
            timeout=5.0,
        )
        if resp.status_code == 200 and len(resp.content) > 512:
            return base64.b64encode(resp.content).decode("ascii")
    except Exception:
        pass
    return None


def _image_role_filename(path: Path, attachment_name: str) -> str:
    # Preserve useful role labels through generic local cache names, without
    # forwarding user paths or arbitrary attachment names.
    match = re.search(r"掌心比例|手掌对比|掌心尺寸|palm[_ -]?scale|尺寸|大小对比|比例图|dimension|size[_ -]?chart|开裂效果|已形变|裂纹初期|形变中|完好组合|全家福|组合图", attachment_name, re.I)
    return f"{path.stem}_{match[0]}{path.suffix}" if match else path.name


def _qa_timeline(item_id: str, duration: float) -> list[int]:
    """Map sampled frames to actual storyboard orders, never treating a frame as a shot."""
    try:
        with httpx.Client(base_url=VIDEO2_API_URL, timeout=12) as client:
            batches = client.get("/api/feishu/status").raise_for_status().json()["batches"]
            project = next(i["project_id"] for b in batches for i in b["items"] if i["id"] == item_id)
            shots = client.get(f"/api/projects/{project}/shots").raise_for_status().json()
        end, spans = 0.0, []
        for shot in sorted(shots, key=lambda row: row["order"]):
            end += float(shot["duration_seconds"])
            spans.append((end, int(shot["order"])))
        if duration <= 1.5 or abs(duration-end) > max(0.6, duration*0.05):
            return []
        return [next(order for limit,order in spans if limit > (i+0.5)*end/12) for i in range(12)]
    except (httpx.HTTPError, KeyError, TypeError, ValueError, StopIteration):
        return []


def _run_one_vlm_qa(task: dict[str, Any]) -> None:
    cfg = _load_vlm_qa_config()
    item_id = task["queue_item_id"]
    video_path = Path(task["video_path"])
    if not cfg:
        return  # Unconfigured -> fail-open (qa_skipped), never touch archived video

    qa_status = "qa_skipped"
    reason = ""
    failed_orders: list[int] = []
    t_start = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="vlm_qa_") as td:
            sheet = Path(td) / "sheet.jpg"
            if not _extract_qa_contact_sheet(video_path, sheet):
                log(f"Async VLM QA skipped for {item_id}: contact sheet extraction failed")
                return
            img_b64 = base64.b64encode(sheet.read_bytes()).decode("ascii")
            prod_ref_b64 = _fetch_product_ref_sheet_b64(item_id)
            timeline = _qa_timeline(item_id, _probe_video_duration_seconds(video_path))
            headers = {"Content-Type": "application/json"}
            if cfg["api_key"]:
                headers["Authorization"] = f"Bearer {cfg['api_key']}"
            if prod_ref_b64:
                user_content = [
                    {
                        "type": "text",
                        "text": (
                            "Image 1 shows the authentic ground-truth product reference photo(s). "
                            "Any novelty/unusual product shape, color, or hollow handle in Image 1 is INTENTIONAL design, NOT a defect. "
                            "Image 2 is a 4x3 chronological video frame grid, read left to right by row. "
                            f"Corresponding storyboard shot numbers: {timeline}. Return shot numbers, not frame numbers. "
                            "Check product_scale_mismatch against a visible reference palm or fingers at the same depth. "
                            "Compare the ratio of one intact unit to the hand, not the frame. Fail only a clear large "
                            "discrepancy in comparable views. Ignore zoom, perspective, intentional compression and "
                            "packaging. For a scale failure include product_scale_mismatch and exact affected shots. "
                            "Inspect Image 2 against Image 1 for SEVERE AI defects ONLY: "
                            "1) product_appearance_mismatch (product morphs into a clearly different shape/type than Image 1), "
                            "2) product_geometry_broken or floating_product_sticker (melted product or oversized photo pasted in mid-air), "
                            "3) hand_clipping, extra_hands_or_limbs, or human_anatomy_deformity (duplicated hands/arms/fingers on one person). "
                            "Intentional pure-black fadeout ending frames, or dark liquid filling a transparent hollow straw/cup during sipping, are NORMAL and NOT defects. "
                            'Reply strict JSON: {"passed": true|false, "reason": "...", "failed_shot_orders": []}'
                        ),
                    },
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{prod_ref_b64}"}},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                ]
            else:
                user_content = [
                    {
                        "type": "text",
                        "text": (
                            "Inspect this 3x2 chronological video frame grid (covering start through final 2 seconds) "
                            "for severe AI video defects ONLY: product_geometry_broken, hand_clipping, "
                            "extra_hands_or_limbs, human_anatomy_deformity, severe_appearance_mismatch. "
                            "Check carefully for duplicated hands/arms/fingers on one person or floating product stickers. "
                            "Intentional pure-black fadeout ending frames are NORMAL and NOT defects. "
                            'Reply strict JSON: {"passed": true|false, "reason": "...", "failed_shot_orders": []}'
                        ),
                    },
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                ]
            body: dict[str, Any] = {
                "model": cfg["model"],
                "temperature": 0.0,
                "max_tokens": 256,
                "messages": [{"role": "user", "content": user_content}],
            }
            if cfg.get("enable_thinking") is not None:
                body["enable_thinking"] = bool(cfg["enable_thinking"])
            endpoint = f"{cfg['api_url']}/chat/completions" if not cfg["api_url"].endswith("/chat/completions") else cfg["api_url"]
            req_timeout = httpx.Timeout(connect=10.0, read=float(cfg["timeout_seconds"]), write=20.0, pool=5.0)

            resp: httpx.Response | None = None
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    resp = httpx.post(endpoint, headers=headers, json=body, timeout=req_timeout)
                    if resp.status_code == 400 and "enable_thinking" in body and "enable_thinking" in resp.text:
                        body.pop("enable_thinking", None)
                        resp = httpx.post(endpoint, headers=headers, json=body, timeout=req_timeout)
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                        time.sleep(1.5)
                        continue
                    break
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_exc = exc
                    if attempt == 0:
                        time.sleep(1.5)
                        continue
                    raise

            if resp is not None and resp.status_code == 200:
                content = (((resp.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
                m = re.search(r"\{[\s\S]*\}", content)
                if m:
                    verdict = json.loads(m.group(0))
                    if not isinstance(verdict.get("passed"), bool):
                        raise ValueError("missing QA verdict")
                    qa_status = "passed" if verdict["passed"] else "failed"
                    reason = str(verdict.get("reason") or "")[:300]
                    failed_orders = [int(x) for x in (verdict.get("failed_shot_orders") or []) if str(x).isdigit()]
                    if timeline:
                        failed_orders = sorted(set(failed_orders).intersection(timeline))
                    if qa_status == "failed" and "product_scale_mismatch" in reason and (not timeline or not failed_orders):
                        qa_status = "needs_review"
                        failed_orders = []
                    log(f"Async VLM QA for {item_id} -> {qa_status} in {time.monotonic() - t_start:.2f}s (failed_shots={failed_orders}, reason={reason[:120]})")
                else:
                    log(f"Async VLM QA non-JSON response for {item_id} in {time.monotonic() - t_start:.2f}s (fail-open)")
            elif resp is not None:
                log(f"Async VLM QA HTTP {resp.status_code} for {item_id} in {time.monotonic() - t_start:.2f}s (fail-open): {resp.text[:160]}")
            elif last_exc is not None:
                raise last_exc
    except Exception as exc:
        log(f"Async VLM QA skipped/timeout for {item_id} after {time.monotonic() - t_start:.2f}s (fail-open): {type(exc).__name__}")
        qa_status = "qa_skipped"

    try:
        rep = video2_post(
            "/api/feishu/bridge/qa/report",
            json_body={
                "queue_item_id": item_id,
                "status": qa_status,
                "reason": reason,
                "failed_shot_orders": failed_orders,
            },
            timeout=15.0,
            retries=2,
        )
        if rep.status_code == 200 and (rep.json().get("isolate_needs_review")) and video_path.is_file():
            iso_dir = Path(task["archive_root"]) / "_needs_review" / task["product_folder"]
            iso_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(video_path), str(iso_dir / video_path.name))
            log(f"Isolated repeatedly failing video to {iso_dir / video_path.name}")
    except Exception as exc:
        log(f"Async VLM QA report warning for {item_id}: {exc}")


def _start_qa_worker_if_needed() -> None:
    global _QA_WORKER_STARTED
    if _QA_WORKER_STARTED:
        return
    _QA_WORKER_STARTED = True

    def _loop() -> None:
        while True:
            task = _QA_QUEUE.get()
            try:
                _run_one_vlm_qa(task)
            except Exception as exc:
                log(f"Async VLM QA worker warning: {exc}")
            finally:
                _QA_QUEUE.task_done()

    threading.Thread(target=_loop, name="feishu-async-vlm-qa", daemon=True).start()


def enqueue_async_vlm_qa(*, queue_item_id: str, video_path: Path, archive_root: Path, product_folder: str) -> None:
    _start_qa_worker_if_needed()
    try:
        _QA_QUEUE.put_nowait({
            "queue_item_id": queue_item_id,
            "video_path": str(video_path),
            "archive_root": str(archive_root),
            "product_folder": product_folder,
        })
    except queue.Full:
        log(f"Async VLM QA queue full; skipping {queue_item_id} (fail-open)")


def send_heartbeat() -> None:
    engines = []
    if check_antigravity_reachable():
        engines.append("antigravity")
    if find_codex_exe():
        engines.append("codex")
    if check_gemini_web_ready():
        engines.append("gemini_web")
    payload = {
        "hostname": socket.gethostname(),
        "sync_dir": str(SYNC_DIR_DEFAULT),
        "archive_dir": str(ARCHIVE_DIR_DEFAULT),
        "available_engines": engines,
        "rea_video_ready": bool(find_rea_video_exe() or (_find_tool("ffmpeg") and _find_tool("ffprobe"))),
        "meta": {"codex_exe": find_codex_exe() or "", "rea_video_exe": find_rea_video_exe() or (_find_tool("ffmpeg") or "")},
    }
    httpx.post(f"{VIDEO2_API_URL}/api/feishu/bridge/heartbeat", json=payload, timeout=5.0)


def start_heartbeat_thread() -> None:
    def _loop() -> None:
        while True:
            try:
                send_heartbeat()
            except Exception:
                pass
            time.sleep(15)

    threading.Thread(target=_loop, name="feishu-bridge-heartbeat", daemon=True).start()


def main() -> None:
    SYNC_DIR_DEFAULT.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR_DEFAULT.mkdir(parents=True, exist_ok=True)
    tunnel = _TUNNEL
    log(f"video2_bridge starting | api={VIDEO2_API_URL} | sync_dir={SYNC_DIR_DEFAULT} | archive_dir={ARCHIVE_DIR_DEFAULT}")
    log(f"Detected tools: codex={find_codex_exe()} | rea-video={find_rea_video_exe()} | antigravity_ready={check_antigravity_reachable()}")
    start_heartbeat_thread()

    while True:
        try:
            if not tunnel.ensure():
                time.sleep(5)
                continue

            # 1. Claim Feishu sync jobs
            r_sync = httpx.post(f"{VIDEO2_API_URL}/api/feishu/bridge/claim-sync", timeout=15.0)
            if r_sync.status_code == 200 and (r_sync.json().get("claimed")):
                process_sync_job(r_sync.json()["claimed"])

            # 2. Claim finished batch video downloads for E:\vast视频\<产品名称>\
            r_dl = httpx.post(f"{VIDEO2_API_URL}/api/feishu/bridge/claim-download", timeout=15.0)
            if r_dl.status_code == 200 and (r_dl.json().get("claimed")):
                process_download_batch(r_dl.json()["claimed"])
        except KeyboardInterrupt:
            log("Bridge stopped by user.")
            break
        except Exception as exc:
            log(f"Loop warning: {exc}")
        time.sleep(3)


if __name__ == "__main__":
    main()
