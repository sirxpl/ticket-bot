"""Allowlisted background worker for dashboard-to-Pi Discord actions.

Only the bot process runs this worker. Jobs are claimed with a lease and each
operation is dispatched explicitly; database values are never treated as code.
"""
import asyncio
import os
import socket

from utils.remote_actions import (
    claim_remote_action,
    complete_remote_action,
    fail_remote_action,
    renew_remote_action_lease,
)

POLL_SECONDS = 2
LEASE_SECONDS = 45
LEASE_RENEW_INTERVAL_SECONDS = 15


def _worker_id():
    return f"{socket.gethostname()}:{os.getpid()}"[:100]


async def dispatch_remote_action(bot, action, payload, job_id=None):
    """Execute one validated action using the already-running Discord client."""
    if action == "get_guild_metadata":
        if not bot.guilds:
            raise RuntimeError("The bot is not connected to a server.")
        guild = bot.guilds[0]
        return {
            "guild_id": str(guild.id),
            "name": str(guild.name),
            "icon_url": str(guild.icon.url) if getattr(guild, "icon", None) else None,
            "roles": [
                {"id": str(role.id), "name": str(role.name),
                 "position": int(getattr(role, "position", 0)),
                 "colour": int(getattr(getattr(role, "colour", None), "value", 0)),
                 "is_default": bool(role.is_default())}
                for role in guild.roles
            ],
            "channels": [
                {"id": str(channel.id), "name": str(channel.name),
                 "category_id": str(channel.category_id) if getattr(channel, "category_id", None) else None,
                 "position": int(getattr(channel, "position", 0)),
                 "mention": str(getattr(channel, "mention", f"<#{channel.id}>"))}
                for channel in guild.text_channels
            ],
            "categories": [
                {"id": str(category.id), "name": str(category.name),
                 "position": int(getattr(category, "position", 0))}
                for category in guild.categories
            ],
        }

    if action == "get_member_roles":
        if not bot.guilds:
            raise RuntimeError("The bot is not connected to a server.")
        guild = bot.guilds[0]
        user_id = int(payload["user_id"])
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except Exception as exc:
                # A missing member is a valid lookup result, not a retryable
                # worker outage. Keep other Discord/API errors retryable.
                import discord
                if isinstance(exc, discord.NotFound):
                    return {
                        "guild_id": str(guild.id),
                        "user_id": str(user_id),
                        "found": False,
                        "role_ids": [],
                    }
                raise
        return {
            "guild_id": str(guild.id),
            "user_id": str(member.id),
            "found": True,
            "role_ids": [str(role.id) for role in member.roles],
        }

    if action == "publish_trial_schedule":
        cog = bot.get_cog("TrialSchedule")
        if cog is None:
            raise RuntimeError("Trial schedule cog is not loaded.")
        message = await cog.publish_or_update(
            channel_id=int(payload["channel_id"]),
            force=bool(payload.get("force", True)),
            operation_id=job_id,
        )
        if message is None:
            raise RuntimeError("Trial schedule was not published; check its channel and bot permissions.")
        return {"channel_id": str(message.channel.id), "message_id": str(message.id)}

    if action == "publish_ticket_panel":
        cog = bot.get_cog("TicketsCog")
        if cog is None:
            raise RuntimeError("Tickets cog is not loaded.")
        draft = payload["draft"]
        outcome = await cog.deploy_panel_from_dashboard(
            channel_id=int(payload["channel_id"]),
            title=str(draft.get("title") or "Request Carry"),
            description=str(draft.get("description") or ""),
            category_id=int(draft["category_id"]) if draft.get("category_id") else None,
            support_role_id=int(draft["support_role_id"]) if draft.get("support_role_id") else None,
            color=str(draft.get("embed_color") or draft.get("color") or "#58b9ff"),
            image_url=draft.get("image_url"),
            thumbnail_url=draft.get("thumbnail_url"),
            footer_text=draft.get("footer_text"),
            fields=draft.get("fields") if isinstance(draft.get("fields"), list) else [],
            components=draft.get("components") if isinstance(draft.get("components"), list) else [],
            operation_id=job_id,
        )
        if not isinstance(outcome, tuple) or len(outcome) != 2:
            raise RuntimeError("Ticket panel publisher returned an unexpected result.")
        success, message = outcome
        if not success:
            raise RuntimeError(str(message or "Ticket panel publishing failed."))
        return {"channel_id": str(payload["channel_id"]), "message": str(message or "Panel published.")}

    if action == "process_application_notice":
        cog = bot.get_cog("CarryApplicationsCog")
        if cog is None:
            raise RuntimeError("Carry applications cog is not loaded.")
        await cog.process_application_notice(payload["application_id"])
        return {"application_id": payload["application_id"], "processed": True}

    if action == "sync_native_pin_permissions":
        cog = bot.get_cog("TicketsCog")
        if cog is None:
            raise RuntimeError("Tickets cog is not loaded.")
        return await cog.sync_native_pin_permissions()

    if action == "deliver_points_log":
        guild = bot.get_guild(int(payload["guild_id"]))
        if guild is None:
            guild = await bot.fetch_guild(int(payload["guild_id"]))
        cog = bot.get_cog("PointsCog")
        if cog is None:
            raise RuntimeError("Points cog is not loaded.")
        details = payload.get("details") or {}
        allowed_fields = {
            "user_id", "username", "amount", "points_after", "gamemode",
            "ticket_number", "thread_id", "actor_id", "actor_name",
            "reason", "details",
        }
        clean_details = {
            key: value for key, value in details.items()
            if key in allowed_fields
        }
        await cog._deliver_log(
            guild, payload["operation"], _raise_errors=True,
            operation_id=job_id, **clean_details
        )
        return {"guild_id": str(guild.id), "operation": payload["operation"], "delivered": True}

    raise ValueError(f"Unsupported remote action: {action}")


async def _renew_remote_action_lease_loop(job_id, worker_id):
    """Keep a claimed job alive until dispatch finishes or ownership is lost."""
    while True:
        await asyncio.sleep(LEASE_RENEW_INTERVAL_SECONDS)
        renewed = await asyncio.to_thread(
            renew_remote_action_lease, job_id, worker_id, LEASE_SECONDS
        )
        if not renewed:
            raise RuntimeError("Remote action lease was lost while dispatching.")


async def _dispatch_with_lease(bot, job_id, worker_id, action, payload):
    """Run an action alongside its lease heartbeat, cancelling on lease loss."""
    dispatch_task = asyncio.create_task(
        dispatch_remote_action(bot, action, payload, job_id),
        name=f"remote-action-dispatch-{job_id}",
    )
    renewal_task = asyncio.create_task(
        _renew_remote_action_lease_loop(job_id, worker_id),
        name=f"remote-action-lease-{job_id}",
    )
    try:
        done, _ = await asyncio.wait(
            {dispatch_task, renewal_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        # If both finish together, lease loss takes precedence over completion.
        if renewal_task in done:
            await renewal_task
        renewal_task.cancel()
        await asyncio.gather(renewal_task, return_exceptions=True)
        return await dispatch_task
    finally:
        for task in (dispatch_task, renewal_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(
            dispatch_task, renewal_task, return_exceptions=True
        )


async def run_remote_action_worker(bot):
    """Poll the shared queue until the Discord client closes."""
    worker_id = _worker_id()
    await bot.wait_until_ready()
    print(f"🔁 Remote action worker started ({worker_id}).", flush=True)

    while not bot.is_closed():
        try:
            job = await asyncio.to_thread(
                claim_remote_action, worker_id, LEASE_SECONDS
            )
            if not job:
                await asyncio.sleep(POLL_SECONDS)
                continue

            job_id = str(job.get("_id") or "")
            try:
                result = await _dispatch_with_lease(
                    bot,
                    job_id,
                    worker_id,
                    job.get("action"),
                    job.get("payload") or {},
                )
                saved = await asyncio.to_thread(
                    complete_remote_action, job_id, worker_id, result
                )
                if not saved:
                    print(f"⚠️ Remote action {job_id} completed after its lease was lost.", flush=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempts = int(job.get("attempts") or 1)
                delay = min(300, 5 * (2 ** max(0, attempts - 1)))
                released = await asyncio.to_thread(
                    fail_remote_action,
                    job_id,
                    worker_id,
                    f"{type(exc).__name__}: {exc}",
                    delay,
                )
                if released:
                    print(
                        f"⚠️ Remote action {job_id} ({job.get('action')}) failed; "
                        f"attempt {attempts}, retry in {delay}s: {type(exc).__name__}: {exc}",
                        flush=True,
                    )
                else:
                    print(
                        f"⚠️ Remote action {job_id} could not be marked failed because "
                        "its lease is no longer active.",
                        flush=True,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(
                f"⚠️ Remote action worker poll failed: {type(exc).__name__}: {exc}",
                flush=True,
            )
            await asyncio.sleep(max(POLL_SECONDS, 5))


def start_remote_action_worker(bot):
    """Start one queue consumer for this Discord client."""
    existing = getattr(bot, "_remote_action_worker_task", None)
    if existing is not None and not existing.done():
        return existing
    task = asyncio.create_task(
        run_remote_action_worker(bot),
        name="remote-action-worker",
    )
    bot._remote_action_worker_task = task
    return task
