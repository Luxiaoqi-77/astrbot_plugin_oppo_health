"""Consume a single explicit owner-requested reply after authorized restart."""

import asyncio
import hashlib
import json
import os
import secrets
import time
from pathlib import Path


def history_hash(history):
    """Hash the exact stored history for a compare-before-dispatch guard."""
    return hashlib.sha256(
        json.dumps(history, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


async def replay_once(plugin):
    """Consume one prepared job; an ambiguous dispatch is never retried.

    Args:
        plugin: OPPO plugin providing the existing target account and adapter.
    """
    from astrbot.api import logger
    from aiocqhttp import Event

    path = Path("data/plugin_data/oppo_health/owner_reply_once.json")
    if not path.exists():
        return
    await asyncio.sleep(25)
    job = json.loads(path.read_text())
    if job.get("status") != "pending":
        return
    if job.get("umo") != plugin.umo or time.time() > job.get("expires_at", 0):
        job["status"] = "skipped_invalid_or_expired"
    else:
        manager = plugin.context.conversation_manager
        cid = await manager.get_curr_conversation_id(plugin.umo)
        conv = await manager.get_conversation(plugin.umo, cid)
        if (
            cid != job["cid"]
            or history_hash(json.loads(conv.history)) != job["history_hash"]
        ):
            job["status"] = "skipped_history_changed"
        else:
            platform = plugin.context.get_platform_inst(plugin.umo.rsplit(":", 2)[0])
            bot = getattr(platform, "bot", None)
            handler = getattr(bot, "_handle_event", None) or getattr(
                bot, "handle_event", None
            )
            if not callable(handler):
                job["status"] = "skipped_adapter_unavailable"
            else:
                job["status"] = "dispatching"
                fd = os.open(path, os.O_WRONLY | os.O_TRUNC)
                with os.fdopen(fd, "w") as stream:
                    json.dump(job, stream, ensure_ascii=False)
                if "replacement_history" in job:
                    from astrbot.core.utils.session_lock import session_lock_manager

                    async with session_lock_manager.acquire_lock(plugin.umo):
                        current = await manager.get_conversation(plugin.umo, cid)
                        if (
                            history_hash(json.loads(current.history))
                            != job["history_hash"]
                        ):
                            job["status"] = "skipped_history_changed"
                            path.write_text(
                                json.dumps(job, ensure_ascii=False, indent=2) + "\n"
                            )
                            return
                        await manager.update_conversation(
                            plugin.umo,
                            cid,
                            history=job["replacement_history"],
                            token_usage=0,
                        )
                uid = int(plugin.umo.rsplit(":", 2)[2])
                message = [{"type": "text", "data": {"text": job["text"]}}]
                if job.get("image_file"):
                    message.append({"type": "image", "data": {"file": job["image_file"]}})
                if "original_image_message_id" in job:
                    image_id = int(job["original_image_message_id"])
                    try:
                        original = await platform.get_client().call_action(
                            "get_msg", message_id=image_id
                        )
                        sender = original.get("sender") or {}
                        images = [
                            part for part in original.get("message", [])
                            if part.get("type") == "image"
                        ]
                        if (
                            str(original.get("message_id")) != str(image_id)
                            or str(sender.get("user_id")) != str(uid)
                            or original.get("message_type") != "private"
                            or len(images) != 1
                        ):
                            raise ValueError("Original QQ image did not match")
                        message.append(images[0])
                    except Exception as exc:
                        job["status"] = "skipped_original_image_unavailable"
                        job["error_type"] = type(exc).__name__
                        path.write_text(json.dumps(job, ensure_ascii=False, indent=2) + "\n")
                        logger.warning("[oppo_health] Owner requested one-off reply: status=%s", job["status"])
                        return
                event = Event.from_payload(
                    dict(
                        post_type="message",
                        message_type="private",
                        sub_type="friend",
                        message_id=secrets.randbelow(2**31 - 1) + 1,
                        self_id=int(plugin.config["bot_qq_id"]),
                        user_id=uid,
                        time=int(time.time()),
                        font=0,
                        message=message,
                        raw_message=job["text"],
                        sender={"user_id": uid, "nickname": "主人授权重新回复"},
                        _owner_requested_replay=True,
                    )
                )
                try:
                    await handler(event)
                    job["status"] = "injected"
                except Exception as exc:
                    job["status"] = "unknown_no_retry"
                    job["error_type"] = type(exc).__name__
    path.write_text(json.dumps(job, ensure_ascii=False, indent=2) + "\n")
    logger.info("[oppo_health] Owner requested one-off reply: status=%s", job["status"])
