"""Speaker management API routes: CRUD and discovery."""

import asyncio
import logging
from aiohttp import web
from qobuz_proxy.backends.dlna.discovery import discover_dlna_devices

logger = logging.getLogger(__name__)


async def _handle_discover_dlna(request: web.Request) -> web.Response:
    """Trigger SSDP discovery and return found DLNA devices."""
    try:
        body = await request.json()
    except Exception:
        body = {}

    timeout = float(body.get("timeout", 5))
    devices = await discover_dlna_devices(timeout=timeout)

    result = {
        "devices": [
            {
                "friendly_name": d.friendly_name,
                "ip": d.ip,
                "port": d.port,
                "model_name": d.model_name,
                "manufacturer": d.manufacturer,
                "udn": d.udn,
                "location": d.location,
            }
            for d in devices
        ],
        "count": len(devices),
    }
    return web.json_response(result)


async def _handle_discover_audio_devices(request: web.Request) -> web.Response:
    """List local audio output devices. Returns 404 if disabled."""
    if not request.app.get("local_audio_enabled", False):
        return web.json_response({"error": "local_audio_ui_disabled"}, status=404)

    try:
        from qobuz_proxy.backends.local.device import list_audio_devices

        devices = list_audio_devices()
        result = {
            "devices": [
                {
                    "name": d.name,
                    "index": d.index,
                    "channels": d.channels,
                    "sample_rate": int(d.default_samplerate),
                    "is_default": d.is_default,
                }
                for d in devices
            ],
        }
        return web.json_response(result)
    except ImportError:
        return web.json_response({"error": "local_audio_dependencies_missing"}, status=404)


async def _handle_get_speakers(request: web.Request) -> web.Response:
    """Return all speakers with config and live status."""
    speakers = request.app["get_speakers"]()
    return web.json_response(speakers)


async def _handle_add_speaker(request: web.Request) -> web.Response:
    """Add a new speaker."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid_json"}, status=400)

    name = body.get("name", "").strip()
    backend = body.get("backend", "dlna")

    if not name:
        return web.json_response({"error": "name is required"}, status=400)

    if backend == "dlna" and not body.get("dlna_ip"):
        return web.json_response({"error": "dlna_ip is required for DLNA backend"}, status=400)

    callback = request.app["on_add_speaker"]
    try:
        result = await callback(body)
        return web.json_response(result, status=201)
    except (ValueError, Exception) as e:
        return web.json_response({"error": str(e)}, status=400)


async def _handle_edit_speaker(request: web.Request) -> web.Response:
    """Edit an existing speaker."""
    speaker_id = request.match_info["speaker_id"]

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid_json"}, status=400)

    callback = request.app["on_edit_speaker"]
    try:
        result = await callback(speaker_id, body)
        return web.json_response(result)
    except KeyError:
        return web.json_response({"error": "speaker not found"}, status=404)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)


async def _handle_remove_speaker(request: web.Request) -> web.Response:
    """Remove a speaker."""
    speaker_id = request.match_info["speaker_id"]

    callback = request.app["on_remove_speaker"]
    try:
        await callback(speaker_id)
        return web.Response(status=204)
    except KeyError:
        return web.json_response({"error": "speaker not found"}, status=404)


async def _handle_set_loudness(request: web.Request) -> web.Response:
    """Set the runtime preset state and return the confirmed value."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid_json"}, status=400)
    if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
        return web.json_response({"error": "enabled must be a boolean"}, status=400)

    speaker_id = request.match_info["speaker_id"]
    speaker = next((s for s in request.app["get_speakers"]() if s["id"] == speaker_id), None)
    if speaker is None or "loudness_enabled" not in speaker["config"]:
        return web.json_response({"error": "Loudness not configured"}, status=404)
    if speaker["status"] in {"disconnected", "starting"}:
        return web.json_response({"error": "speaker not running"}, status=409)
    try:
        enabled = await request.app["on_set_loudness"](speaker_id, body["enabled"])
    except KeyError:
        return web.json_response({"error": "speaker not found"}, status=404)
    except (ValueError, RuntimeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"enabled": enabled})


async def _handle_control_speaker(request: web.Request) -> web.Response:
    """Queue a semantic playback action and acknowledge without waiting for playback."""
    speaker_id = request.match_info["speaker_id"]
    action = request.match_info["action"]
    if action not in {"play", "pause", "toggle", "next", "previous"}:
        return web.json_response({"error": "unsupported playback action"}, status=404)

    # Reject unknown or offline speakers before acknowledging the request.
    speakers = request.app["get_speakers"]()
    speaker = next((s for s in speakers if s["id"] == speaker_id), None)
    if speaker is None:
        return web.json_response({"error": "speaker not found"}, status=404)
    if speaker["status"] in {"disconnected", "starting"}:
        return web.json_response({"error": "speaker not running"}, status=409)

    async def execute() -> None:
        try:
            result = await request.app["on_control_speaker"](speaker_id, action)
            if not result["accepted"]:
                logger.warning("Playback action rejected: %s on %s", action, speaker_id)
        except Exception:
            logger.exception("Playback action failed: %s on %s", action, speaker_id)

    # Hold a strong reference until completion, including after HTTP disconnect.
    tasks = request.app.setdefault("_control_tasks", set())
    task = asyncio.create_task(execute())
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return web.json_response(
        {"speaker_id": speaker_id, "action": action, "accepted": True, "queued": True},
        status=202,
    )


async def _handle_play_album(request: web.Request) -> web.Response:
    """Load an album, requiring acknowledgement from the authoritative queue."""
    import re

    album_id = request.match_info["album_id"]
    if not re.fullmatch(r"[A-Za-z0-9]{1,64}", album_id):
        return web.json_response({"error": "invalid album ID"}, status=400)
    speaker_id = request.match_info["speaker_id"]
    speakers = request.app["get_speakers"]()
    speaker = next((s for s in speakers if s["id"] == speaker_id), None)
    if speaker is None:
        return web.json_response({"error": "speaker not found"}, status=404)
    if speaker["status"] in {"disconnected", "starting"}:
        return web.json_response({"error": "speaker not running"}, status=409)
    try:
        accepted = await asyncio.wait_for(request.app["on_play_album"](speaker_id, album_id), 25)
    except (asyncio.TimeoutError, RuntimeError) as exc:
        logger.warning("Album launch failed: %s", exc)
        return web.json_response({"error": "Qobuz did not acknowledge album launch"}, status=502)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=422)
    if not accepted:
        return web.json_response({"error": "select this speaker in Qobuz first"}, status=409)
    return web.json_response({"accepted": True, "album_id": album_id})


def register_speaker_routes(app: web.Application) -> None:
    """Register speaker management routes."""
    app.router.add_post("/api/speakers/{speaker_id}/albums/{album_id}/play", _handle_play_album)
    app.router.add_post("/api/discover/dlna", _handle_discover_dlna)
    app.router.add_get("/api/discover/audio-devices", _handle_discover_audio_devices)
    app.router.add_get("/api/speakers", _handle_get_speakers)
    app.router.add_put("/api/speakers/{speaker_id}/loudness", _handle_set_loudness)
    app.router.add_post("/api/speakers", _handle_add_speaker)
    app.router.add_put("/api/speakers/{speaker_id}", _handle_edit_speaker)
    app.router.add_delete("/api/speakers/{speaker_id}", _handle_remove_speaker)
    app.router.add_post("/api/speakers/{speaker_id}/actions/{action}", _handle_control_speaker)
