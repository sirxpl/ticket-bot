import asyncio
import datetime as dt
import hashlib
import logging
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.storage import (
    get_trial_schedule_settings,
    save_trial_schedule_settings,
    get_trial_schedule_user_mode,
    save_trial_schedule_user_mode,
)

logger = logging.getLogger("trial_schedule")

EASTERN = ZoneInfo("America/New_York")

DOC_URL = (
    "https://docs.google.com/document/d/"
    "1NzhAEK4WJ9cA2gDCcACtW-HXQHhJplrE-_ZKkPWXIJk/"
    "edit?tab=t.pdj0ytau4jf4"
)

# Limitation starts September 2, 2026 at 11:00 PM Eastern Time.
ANCHOR = dt.datetime(2026, 9, 2, 23, 0, tzinfo=EASTERN)

# Every trial lasts 3 hours.
SLOT = dt.timedelta(hours=3)

TRIALS = [
    ("<:TDS_Limitation:1565028377889345606>", "Limitation"),
    ("<:TDS_Flying:1565028545741193326>", "Flying"),
    ("<:TDS_Jailed:1565028231344685196>", "Jailed Towers"),
    ("<:TDS_Exploding:1565028336340566147>", "Exploding"),
    ("<:TDS_Inflation:1565028639781818500>", "Inflation"),
    ("<:TDS_Committed:1565028419408896090>", "Committed"),
    ("<:TDS_Hidden:1565028158162337792>", "Hidden"),
    ("<:TDS_Broke:1565028572891062334>", "Broke"),
    ("<:TDS_Healthy:1565028450245288016>", "Healthy"),
    ("<:TDS_Speedy:1565028489315487915>", "Speedy"),
    ("<:TDS_Glass:1565028193155555549>", "Glass"),
    ("<:TDS_Quarantine:1565028603664797817>", "Quarantine"),
    ("<:TDS_Fog:1565028513575342281>", "Fog"),
]


class TrialScheduleView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Button(
                label="Modifier strategies",
                url=DOC_URL,
                style=discord.ButtonStyle.link,
                emoji="📖",
            )
        )


def _slot_number(now: dt.datetime) -> int:
    now = now.astimezone(EASTERN)

    return int(
        (now - ANCHOR).total_seconds()
        // SLOT.total_seconds()
    )


def _slot_start(number: int) -> dt.datetime:
    return ANCHOR + SLOT * number


def _discord_timestamp(
    when: dt.datetime,
    style: str,
) -> str:
    return f"<t:{int(when.timestamp())}:{style}>"


def build_trial_schedule_embed(
    now: dt.datetime | None = None,
) -> tuple[discord.Embed, int]:
    now = (
        now or dt.datetime.now(EASTERN)
    ).astimezone(EASTERN)

    slot_number = _slot_number(now)

    # Before the schedule begins, start at Limitation.
    first_slot = max(slot_number, 0)

    lines = []

    current_start = _slot_start(first_slot)
    current_end = current_start + SLOT

    # ---------------------------------------------------------
    # CURRENTLY ACTIVE TRIAL
    # ---------------------------------------------------------
    if current_start <= now < current_end:
        emoji, name = TRIALS[first_slot % len(TRIALS)]

        lines.append(
            f"{emoji} 🟢 **{name}** "
            f"ends {_discord_timestamp(current_end, 'R')}"
        )

        # The first upcoming trial gets "starts".
        upcoming_start = first_slot + 1

        emoji, name = TRIALS[
            upcoming_start % len(TRIALS)
        ]

        start_time = _slot_start(upcoming_start)

        lines.append(
            f"{emoji} **{name}** "
            f"starts {_discord_timestamp(start_time, 't')}"
        )

        upcoming_start += 1

    # ---------------------------------------------------------
    # BEFORE THE FIRST TRIAL
    # ---------------------------------------------------------
    else:
        emoji, name = TRIALS[
            first_slot % len(TRIALS)
        ]

        start_time = _slot_start(first_slot)

        lines.append(
            f"{emoji} **{name}** "
            f"starts {_discord_timestamp(start_time, 't')}"
        )

        upcoming_start = first_slot + 1

    # ---------------------------------------------------------
    # REMAINING TRIALS
    # ---------------------------------------------------------
    #
    # Display exactly one full rotation.
    # This prevents the currently active/upcoming trial
    # from appearing twice.
    #
    for slot_no in range(
        upcoming_start,
        first_slot + len(TRIALS),
    ):
        emoji, name = TRIALS[
            slot_no % len(TRIALS)
        ]

        start_time = _slot_start(slot_no)

        lines.append(
            f"{emoji} **{name}** "
            f"{_discord_timestamp(start_time, 't')}"
        )

    embed = discord.Embed(
        title="Trial Schedule",
        description="\n".join(lines),
        color=discord.Color.from_rgb(
            47,
            49,
            54,
        ),
    )

    return embed, slot_number


def build_trial_schedule_v2_view(description: str):
    layout_cls = getattr(discord.ui, "LayoutView", None)
    container_cls = getattr(discord.ui, "Container", None)
    text_display_cls = getattr(discord.ui, "TextDisplay", None)
    separator_cls = getattr(discord.ui, "Separator", None)
    action_row_cls = getattr(discord.ui, "ActionRow", None)
    if not all((layout_cls, container_cls, text_display_cls, action_row_cls)):
        return None

    class TrialScheduleV2View(layout_cls):
        def __init__(self):
            super().__init__()
            container = container_cls(accent_color=discord.Color.blurple())
            container.add_item(text_display_cls("## 🗓️ Trial Schedule"))
            if separator_cls:
                container.add_item(separator_cls())
            container.add_item(text_display_cls(description))
            row = action_row_cls()
            row.add_item(
                discord.ui.Button(
                    label="Modifier strategies",
                    url=DOC_URL,
                    style=discord.ButtonStyle.link,
                    emoji="📖",
                )
            )
            container.add_item(row)
            self.add_item(container)

    return TrialScheduleV2View()


def trial_schedule_message(embed, mode: str):
    if mode == "components_v2":
        description = embed.description or ""
        view = build_trial_schedule_v2_view(description)
        if view is not None:
            return {"view": view}
    return {"embed": embed, "view": TrialScheduleView()}


class TrialSchedule(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
    ):
        self.bot = bot
        self._last_slot = None
        self._update_lock = asyncio.Lock()

        # Discord can temporarily block the host after repeated global 429s.
        # Do not keep retrying the trial schedule every minute while that
        # happens; respect Retry-After and add exponential backoff.
        self._rate_limit_until = 0.0
        self._rate_limit_failures = 0

        # A 403 is a configuration/permission failure, not a rate limit.
        # Remember the affected channel for this process so the background
        # updater does not repeatedly request a channel it cannot access.
        # The public slash command remains independent of this publisher.
        self._forbidden_channel_id = None

        self.auto_updater.start()

    def cog_unload(self):
        self.auto_updater.cancel()

    def _rate_limit_retry_after(self, exc: discord.HTTPException) -> float:
        """Return Discord's Retry-After value, if the response supplied one."""
        try:
            value = exc.response.headers.get("Retry-After")
            return float(value) if value else 0.0
        except (AttributeError, TypeError, ValueError):
            return 0.0

    def _rate_limit_delay(self, exc: discord.HTTPException) -> float:
        retry_after = self._rate_limit_retry_after(exc)
        # If Discord did not provide a usable value, back off exponentially.
        fallback = min(3600.0, 60.0 * (2 ** min(self._rate_limit_failures, 5)))
        return max(1.0, retry_after, fallback)

    async def publish_or_update(
        self,
        channel_id: int | str | None = None,
        force: bool = False,
        operation_id: str | None = None,
    ):
        async with self._update_lock:
            now = asyncio.get_running_loop().time()
            if not force and now < self._rate_limit_until:
                return None
            cfg = get_trial_schedule_settings()

            target_id = str(
                channel_id
                or cfg.get("channel_id")
                or ""
            ).strip()

            if not target_id:
                return None

            if self._forbidden_channel_id == target_id and not force:
                return None
            if self._forbidden_channel_id != target_id:
                self._forbidden_channel_id = None

            try:
                channel = (
                    self.bot.get_channel(
                        int(target_id)
                    )
                    or await self.bot.fetch_channel(
                        int(target_id)
                    )
                )

            except (
                discord.HTTPException,
                discord.NotFound,
                discord.Forbidden,
                ValueError,
                TypeError,
            ) as exc:
                if isinstance(exc, discord.HTTPException) and exc.status == 429:
                    self._rate_limit_failures += 1
                    delay = self._rate_limit_delay(exc)
                    self._rate_limit_until = (
                        asyncio.get_running_loop().time() + delay
                    )
                    logger.warning(
                        "Trial schedule channel lookup hit Discord 429; "
                        "pausing retries for %.0fs (failure #%d): %s",
                        delay,
                        self._rate_limit_failures,
                        exc,
                    )
                else:
                    if isinstance(exc, discord.Forbidden):
                        self._forbidden_channel_id = target_id
                        logger.error(
                            "Trial schedule publishing is paused for channel "
                            "%s because Discord denied access (403 / Missing "
                            "Access). The /trial_schedule command remains "
                            "available. Correct the bot's channel permissions "
                            "or change the configured channel; restarting the "
                            "bot also retries the configured channel: %s",
                            target_id,
                            exc,
                        )
                    else:
                        logger.warning(
                            "Could not resolve trial schedule channel %s: %s",
                            target_id,
                            exc,
                        )
                return None

            # A successful channel lookup means access has been restored.
            self._forbidden_channel_id = None

            embed, slot_no = build_trial_schedule_embed()
            message_kwargs = trial_schedule_message(
                embed, cfg.get("display_mode", "embed")
            )

            message = None
            stored_message_id = cfg.get(
                "message_id"
            )

            same_channel = (
                str(
                    cfg.get("channel_id")
                    or ""
                )
                == target_id
            )

            # Try to find the existing public schedule message.
            if stored_message_id and same_channel:
                try:
                    message = (
                        await channel.fetch_message(
                            int(stored_message_id)
                        )
                    )

                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                    ValueError,
                    TypeError,
                ):
                    message = None

            try:
                if message:
                    # Only edit the public message when
                    # the actual 3-hour trial changes.
                    if (
                        force
                        or self._last_slot
                        != slot_no
                    ):
                        await message.edit(**message_kwargs)

                else:
                    # Create the public schedule message. Dashboard queue
                    # retries reuse a deterministic nonce for this job.
                    send_kwargs = dict(message_kwargs)
                    if operation_id:
                        send_kwargs["nonce"] = hashlib.sha256(
                            str(operation_id).encode("utf-8")
                        ).hexdigest()[:24]
                    message = await channel.send(**send_kwargs)

                    save_trial_schedule_settings(
                        {
                            "channel_id": target_id,
                            "message_id": str(
                                message.id
                            ),
                        }
                    )

                self._last_slot = slot_no
                self._rate_limit_failures = 0
                self._rate_limit_until = 0.0

                return message

            except discord.HTTPException as exc:
                if exc.status == 429:
                    self._rate_limit_failures += 1
                    delay = self._rate_limit_delay(exc)
                    self._rate_limit_until = (
                        asyncio.get_running_loop().time() + delay
                    )
                    logger.warning(
                        "Trial schedule hit Discord 429; backing off for %.0fs "
                        "(failure #%d): %s",
                        delay,
                        self._rate_limit_failures,
                        exc,
                    )
                else:
                    # A successful non-429 request resets the backoff state;
                    # other HTTP errors should not be treated as rate limits.
                    logger.warning(
                        "Trial schedule Discord API request failed: %s",
                        exc,
                    )

                return None

    @tasks.loop(seconds=60)
    async def auto_updater(self):
        # Keep unexpected background-task errors from terminating this loop.
        # The slash command builds its response separately and does not depend
        # on the public announcement channel being reachable.
        try:
            cfg = get_trial_schedule_settings()

            if not cfg.get("enabled"):
                return

            if not cfg.get("channel_id"):
                return

            if str(cfg.get("channel_id")) == self._forbidden_channel_id:
                return

            current_slot = _slot_number(
                dt.datetime.now(EASTERN)
            )

            # The public schedule only needs to be edited
            # when the 3-hour trial changes.
            if self._last_slot != current_slot:
                await self.publish_or_update()
        except Exception:
            logger.exception(
                "Unexpected Trial Schedule background update error; "
                "the updater will retry on its next interval."
            )

    @auto_updater.before_loop
    async def before_auto_updater(self):
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="trial_schedule",
        description="View the current Trial Schedule",
    )
    @app_commands.allowed_contexts(
        guilds=True,
        dms=True,
        private_channels=True,
    )
    @app_commands.allowed_installs(
        guilds=True,
        users=True,
    )
    async def trial_schedule(
        self,
        interaction: discord.Interaction,
    ):
        # Anyone can use this command from any channel. Show the schedule
        # directly in the command response instead of sending a separate DM.
        embed, _ = build_trial_schedule_embed()
        mode = get_trial_schedule_user_mode(interaction.user.id)
        message_kwargs = trial_schedule_message(
            embed, mode
        )

        await interaction.response.send_message(
            **message_kwargs,
        )

    @app_commands.command(
        name="trial_schedule_settings",
        description="Choose the Trial Schedule display style.",
    )
    @app_commands.describe(
        style="Choose whether the schedule uses an embed or Components V2.",
    )
    @app_commands.choices(
        style=[
            app_commands.Choice(name="Embed", value="embed"),
            app_commands.Choice(name="Components V2", value="components_v2"),
        ]
    )
    @app_commands.allowed_contexts(
        guilds=True,
        dms=True,
        private_channels=True,
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    async def trial_schedule_settings(
        self,
        interaction: discord.Interaction,
        style: app_commands.Choice[str],
    ):
        save_trial_schedule_user_mode(interaction.user.id, style.value)
        await interaction.response.send_message(
            f"✅ Your `/trial_schedule` responses will now use **{style.name}**.",
            ephemeral=True,
        )


async def setup(
    bot: commands.Bot,
):
    await bot.add_cog(
        TrialSchedule(bot)
    )
