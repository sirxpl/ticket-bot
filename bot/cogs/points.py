"""Discord commands, Components V2 audit delivery, and Points channel automation."""
import asyncio
import hashlib
import logging

import discord
from discord import app_commands
from discord.ext import commands

from utils import points

logger = logging.getLogger("points.cog")

LOG_PRESENTATION = {
    "manual_add": ("➕ Points Added", discord.Color.green()),
    "manual_subtract": ("➖ Points Subtracted", discord.Color.orange()),
    "manual_set": ("🎯 Points Balance Set", discord.Color.blurple()),
    "leaderboard_removed": ("👤 User Removed from Leaderboard", discord.Color.orange()),
    "excluded": ("🚫 Automatic Points Exclusion", discord.Color.orange()),
    "included": ("✅ Automatic Points Inclusion", discord.Color.green()),
    "automatic_awarded": ("✨ Automatic Points Awarded", discord.Color.green()),
    "automatic_skipped": ("⚠️ Automatic Points Skipped", discord.Color.orange()),
    "duplicate_ticket": ("🛡️ Duplicate Ticket Prevented", discord.Color.orange()),
    "format_passed": ("✅ Format Checker Passed", discord.Color.green()),
    "format_rejected": ("❌ Format Checker Rejected", discord.Color.red()),
    "thread_created": ("🧵 Automation Thread Created", discord.Color.blurple()),
    "thread_archived": ("📦 Automation Thread Archived", discord.Color.blurple()),
    "thread_failed": ("⚠️ Automation Thread Failed", discord.Color.orange()),
    "settings_updated": ("⚙️ Points Settings Updated", discord.Color.blurple()),
}


def _v2_notice(title, body, *, okay=True):
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(
        accent_color=discord.Color.green() if okay else discord.Color.orange()
    )
    container.add_item(discord.ui.TextDisplay("## " + title))
    container.add_item(discord.ui.Separator())
    container.add_item(discord.ui.TextDisplay(body))
    view.add_item(container)
    return view


def _member_name(member):
    return str(getattr(member, "display_name", None) or member)


class _SafeThreadName(dict):
    def __missing__(self, key):
        return "{" + key + "}"


class _PointsSetButton(discord.ui.Button):
    def __init__(self, owner_view, *, confirm):
        self.owner_view = owner_view
        self.is_confirm = confirm
        super().__init__(
            label="Confirm" if confirm else "Cancel",
            style=discord.ButtonStyle.success if confirm else discord.ButtonStyle.secondary,
        )

    async def callback(self, interaction: discord.Interaction):
        if self.is_confirm:
            await self.owner_view.confirm(interaction)
        else:
            await self.owner_view.cancel(interaction)


class _PointsSetConfirmationView(discord.ui.LayoutView):
    def __init__(self, cog, actor, target, amount, reason, current_points):
        super().__init__(timeout=120)
        self.cog = cog
        self.actor_id = actor.id
        self.target = target
        self.amount = float(amount)
        self.reason = str(reason).strip()[:500]
        self.current_points = float(current_points or 0)
        self._finished = False
        self.message = None

        container = discord.ui.Container(accent_color=discord.Color.orange())
        container.add_item(discord.ui.TextDisplay("## Confirm Points Adjustment"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"Are you sure you want to set **{discord.utils.escape_markdown(_member_name(target))}**'s points?"
            f"\n\n**Current balance:** {self.current_points:g}"
            f"\n**New balance:** {self.amount:g}"
            f"\n**Difference:** {self.amount - self.current_points:+g}"
            f"\n**Reason:** {discord.utils.escape_mentions(self.reason)}"
        ))
        self.confirm_button = _PointsSetButton(self, confirm=True)
        self.cancel_button = _PointsSetButton(self, confirm=False)
        container.add_item(discord.ui.ActionRow(self.confirm_button, self.cancel_button))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.actor_id:
            await interaction.response.send_message(
                "Only the Carry Manager who started this adjustment can confirm or cancel it.",
                ephemeral=True,
            )
            return False
        return True

    def _disable_buttons(self):
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    async def cancel(self, interaction: discord.Interaction):
        if self._finished:
            return
        self._finished = True
        self._disable_buttons()
        await interaction.response.edit_message(
            view=_v2_notice("Adjustment Cancelled", "No points were changed.", okay=False)
        )
        self.stop()

    async def confirm(self, interaction: discord.Interaction):
        if self._finished:
            return
        self._finished = True
        self._disable_buttons()
        await interaction.response.defer()
        try:
            still_allowed = await asyncio.to_thread(
                points.has_points_set_access, interaction.user
            )
            if not still_allowed:
                await interaction.edit_original_response(
                    view=_v2_notice(
                        "Permission Changed",
                        "Your Carry Manager access is no longer active. No points were changed.",
                        okay=False,
                    )
                )
                self.stop()
                return

            result = await asyncio.to_thread(
                points.adjust_points,
                interaction.guild.id,
                self.target.id,
                _member_name(self.target),
                "set",
                self.amount,
                self.reason,
                interaction.user.id,
                _member_name(interaction.user),
            )
            previous = float(result.get("points_before", self.current_points))
            updated = float(result.get("points", self.amount))
            await self.cog._deliver_log(
                interaction.guild,
                "manual_set",
                user_id=self.target.id,
                username=_member_name(self.target),
                amount=self.amount,
                points_after=updated,
                reason=self.reason,
                actor_id=interaction.user.id,
                actor_name=_member_name(interaction.user),
            )
            public_body = (
                f"**Member:** {self.target.mention}\n"
                f"**Previous balance:** {previous:g} points\n"
                f"**New balance:** {updated:g} points\n"
                f"**Difference:** {updated - previous:+g} points\n"
                f"**Reason:** {discord.utils.escape_mentions(self.reason)}\n"
                f"**Changed by:** <@{interaction.user.id}>"
            )
            try:
                if interaction.channel is not None:
                    await interaction.channel.send(
                        view=_v2_notice("🎯 Points Balance Set", public_body),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            except Exception:
                logger.exception("Points were saved but the public set announcement failed")
            await interaction.edit_original_response(
                view=_v2_notice(
                    "Points Updated",
                    f"{discord.utils.escape_markdown(_member_name(self.target))}'s balance is now **{updated:g} points**. "
                    "The adjustment was recorded in Points history.",
                )
            )
        except Exception:
            logger.exception("Confirmed Points balance set failed")
            await interaction.edit_original_response(
                view=_v2_notice(
                    "Points Not Updated",
                    "The point change could not be saved. No success was recorded.",
                    okay=False,
                )
            )
        finally:
            self.stop()

    async def on_timeout(self):
        if self._finished:
            return
        self._finished = True
        self._disable_buttons()
        if self.message is not None:
            try:
                await self.message.edit(
                    view=_v2_notice("Confirmation Expired", "No points were changed.", okay=False)
                )
            except discord.HTTPException:
                logger.debug("Could not update expired Points confirmation message")
        self.stop()



class PointsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _allowed(self, interaction, *, manager_only=False):
        if not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return False
        try:
            if manager_only:
                allowed = await asyncio.to_thread(points.has_points_manager_access, interaction.user)
            else:
                allowed = await asyncio.to_thread(
                    points.has_points_command_access, interaction.user, interaction.guild.id
                )
        except Exception:
            logger.exception("Could not check Points command permissions")
            allowed = False
        if not allowed:
            await interaction.response.send_message(
                view=_v2_notice(
                    "Points Access Required",
                    "You do not have permission to use this Points command. Ask a Carry Manager to review Points access settings.",
                    okay=False,
                ),
                ephemeral=True,
            )
            return False
        return True

    async def _announce_public(self, interaction, title, body, *, okay=True):
        """Post a successful Points management action where the whole channel can see it."""
        channel = interaction.channel
        if channel is None or not hasattr(channel, "send"):
            logger.warning("Could not publish Points announcement: interaction channel unavailable")
            return False
        try:
            await channel.send(
                view=_v2_notice(title, body, okay=okay),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True
        except Exception:
            logger.exception("Could not publish Points management announcement")
            return False

    async def _post_automatic_award_summary(self, thread, ticket_number, gamemode, amount, awarded, excluded):
        """Post the actual automatic-points result inside its Format Checker thread."""
        awarded = list(awarded or [])
        excluded = list(excluded or [])
        total = len(awarded) * float(amount)
        amount_label = f"{float(amount):+g}"
        total_label = f"{total:+g}"
        positive = float(amount) >= 0
        container = discord.ui.Container(
            accent_color=discord.Color.green() if awarded and positive else discord.Color.orange()
        )
        container.add_item(discord.ui.TextDisplay(
            "## " + (("✨ Automatic Points Awarded" if positive else "⚠️ Automatic Points Deducted") if awarded else "⚠️ No Automatic Points Awarded")
        ))
        container.add_item(discord.ui.Separator())
        lines = [
            f"**Gamemode:** {discord.utils.escape_markdown(str(gamemode))}",
            f"**Ticket:** {ticket_number}",
        ]
        if awarded:
            lines.append(f"**Points per member:** {amount_label}")
            lines.append(f"**Total point change:** {total_label} points")
            lines.append("")
            lines.append("**Recipients**")
            lines.extend(f"• <@{user_id}> — **{amount_label} points**" for user_id in awarded)
        else:
            lines.append("No points were added for this ticket.")
        if excluded:
            lines.append("")
            lines.append("**Excluded from automatic points**")
            lines.extend(f"• <@{user_id}>" for user_id in excluded)
        body = "\n".join(lines)
        if len(body) > 3800:
            body = body[:3750] + "\n… Additional recipients omitted from this summary."
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay("-# Carry Ticket Bot • Automatic Points"))
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(container)
        try:
            await thread.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            logger.exception("Could not post automatic-points summary in thread=%s", thread.id)

    async def _manual_adjust(self, interaction, user, mode, amount, reason):
        if user.bot:
            await interaction.response.send_message(
                view=_v2_notice("Invalid User", "Points cannot be assigned to bot accounts.", okay=False),
                ephemeral=True,
            )
            return
        if not await self._allowed(interaction):
            return
        # Defer publicly so the successful result can replace the interaction's
        # original response instead of creating a second channel message.
        await interaction.response.defer(ephemeral=False)
        try:
            result = await asyncio.to_thread(
                points.adjust_points,
                interaction.guild.id, user.id, _member_name(user), mode, amount, reason,
                interaction.user.id, _member_name(interaction.user),
            )
        except ValueError as error:
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                logger.warning("Could not remove deferred Points response after validation failure")
            await interaction.followup.send(
                view=_v2_notice("Invalid Points Change", str(error), okay=False), ephemeral=True
            )
            return
        except Exception:
            logger.exception("Manual Points command failed")
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                logger.warning("Could not remove deferred Points response after save failure")
            await interaction.followup.send(
                view=_v2_notice("Points Not Updated", "The point change could not be saved. No success was recorded.", okay=False),
                ephemeral=True,
            )
            return
        action = {"add": "manual_add", "subtract": "manual_subtract"}[mode]
        points_after = float(result.get("points", 0))
        change = float(amount) if mode == "add" else -float(amount)
        await self._deliver_log(
            interaction.guild, action, user_id=user.id, username=_member_name(user),
            amount=change,
            points_after=points_after, reason=reason,
            actor_id=interaction.user.id, actor_name=_member_name(interaction.user),
        )
        public_body = (
            f"**Member:** {user.mention}\n"
            f"**Change:** {change:+g} points\n"
            f"**New balance:** {points_after:g} points\n"
            f"**Reason:** {discord.utils.escape_mentions(reason)}\n"
            f"**Changed by:** <@{interaction.user.id}>"
        )
        await interaction.edit_original_response(
            view=_v2_notice(
                "➕ Points Added" if mode == "add" else "➖ Points Subtracted",
                public_body,
                okay=mode == "add",
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="points-leaderboard", description="Show the server's Carry Team Points leaderboard")
    @app_commands.guild_only()
    async def points_leaderboard(self, interaction: discord.Interaction):
        """Display the current server leaderboard publicly using Components V2."""
        await interaction.response.defer()
        try:
            leaderboard = await asyncio.to_thread(
                points.get_points_leaderboard, interaction.guild.id, 1, ""
            )
        except Exception:
            logger.exception("Could not load the Points leaderboard for Discord")
            await interaction.edit_original_response(
                view=_v2_notice(
                    "Leaderboard Unavailable",
                    "The Points leaderboard could not be loaded right now. Please try again shortly.",
                    okay=False,
                )
            )
            return

        rows = leaderboard.get("items") or []
        total = int(leaderboard.get("total", 0))
        container = discord.ui.Container(accent_color=discord.Color.blurple())
        container.add_item(discord.ui.TextDisplay("## 🏆 Carry Team Points Leaderboard"))
        container.add_item(discord.ui.Separator())
        if rows:
            lines = []
            for index, row in enumerate(rows, start=1):
                user_id = str(row.get("user_id") or "").strip()
                if not user_id.isdigit():
                    continue
                points_value = float(row.get("points", 0))
                lines.append(f"**#{index}** <@{user_id}> — **{points_value:g}** points")
            body = "\n".join(lines) if lines else "No leaderboard members are available yet."
            container.add_item(discord.ui.TextDisplay(body))
        else:
            container.add_item(discord.ui.TextDisplay("No points have been recorded yet."))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"-# Showing {len(rows)} of {total} members • Carry Ticket Bot"
        ))
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(container)
        await interaction.edit_original_response(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="points-add", description="Add points to a Carry Team member")
    @app_commands.guild_only()
    @app_commands.describe(user="Member receiving points", amount="Number of points to add", reason="Why points are being added")
    async def points_add(self, interaction: discord.Interaction, user: discord.Member, amount: app_commands.Range[float, 0.01, 1_000_000_000.0], reason: str):
        await self._manual_adjust(interaction, user, "add", amount, reason)

    @app_commands.command(name="points-subtract", description="Subtract points from a Carry Team member")
    @app_commands.guild_only()
    @app_commands.describe(user="Member losing points", amount="Number of points to subtract", reason="Why points are being subtracted")
    async def points_subtract(self, interaction: discord.Interaction, user: discord.Member, amount: app_commands.Range[float, 0.01, 1_000_000_000.0], reason: str):
        await self._manual_adjust(interaction, user, "subtract", amount, reason)


    @app_commands.command(name="view-points", description="View a server member's Carry Team Points profile")
    @app_commands.guild_only()
    @app_commands.describe(user="Member to view; leave blank to view your own points")
    async def view_points(self, interaction: discord.Interaction, user: discord.Member = None):
        target = user or interaction.user
        await interaction.response.defer()
        try:
            profile = await asyncio.to_thread(
                points.get_points_profile, interaction.guild.id, target.id, 5
            )
        except Exception:
            logger.exception("Could not load a member's Points profile")
            await interaction.edit_original_response(
                view=_v2_notice(
                    "Points Profile Unavailable",
                    "This member's Points profile could not be loaded right now. Please try again shortly.",
                    okay=False,
                )
            )
            return

        balance = float(profile.get("points", 0) or 0)
        history = profile.get("history") or []
        display_name = discord.utils.escape_markdown(_member_name(target))
        container = discord.ui.Container(accent_color=discord.Color.blurple())
        container.add_item(discord.ui.Section(
            discord.ui.TextDisplay(
                f"## {display_name}\n-# Carry Team Points Profile"
            ),
            accessory=discord.ui.Thumbnail(
                target.display_avatar.url,
                description=f"{_member_name(target)} profile picture",
            ),
        ))
        container.add_item(discord.ui.Separator())
        if balance > 0:
            container.add_item(discord.ui.TextDisplay(f"### Total Points\n**{balance:g}**"))
        else:
            container.add_item(discord.ui.TextDisplay("**User does not have any points.**"))

        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay("### Recent Points History"))
        if not history:
            container.add_item(discord.ui.TextDisplay("No points history yet."))
        else:
            history_lines = []
            labels = {
                "manual_add": "Points added",
                "manual_subtract": "Points subtracted",
                "manual_set": "Balance set",
                "automatic_awarded": "Automatic points",
            }
            for entry in history[:5]:
                action = str(entry.get("action") or "")
                label = labels.get(action, "Points updated")
                amount = float(entry.get("amount", 0) or 0)
                if action == "manual_set":
                    before = entry.get("points_before")
                    after = entry.get("points_after")
                    if before is not None and after is not None:
                        change = f"Balance: {float(before):g} → {float(after):g}"
                    else:
                        change = f"Set balance to {float(after or 0):g}"
                else:
                    change = f"{amount:+g} points"
                actor_id = str(entry.get("actor_id") or "")
                actor = f"<@{actor_id}>" if actor_id.isdigit() else discord.utils.escape_mentions(
                    str(entry.get("actor_name") or "Unknown")
                )
                reason_text = discord.utils.escape_mentions(
                    str(entry.get("reason") or "No reason provided.")
                )[:180]
                timestamp = discord.utils.parse_time(str(entry.get("created_at") or ""))
                when = f"<t:{int(timestamp.timestamp())}:R>" if timestamp else "Time unavailable"
                history_lines.append(
                    f"**{label}** · **{change}**\n"
                    f"Reason: {reason_text}\n"
                    f"By: {actor} · {when}"
                )
            container.add_item(discord.ui.TextDisplay("\n\n".join(history_lines)))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay("-# Showing up to 5 most recent point transactions"))
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(container)
        await interaction.edit_original_response(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="points-set", description="Set a server member's total Carry Team Points")
    @app_commands.guild_only()
    @app_commands.describe(
        user="Member whose points will be set",
        amount="New total points balance",
        reason="Why the balance is being changed",
    )
    async def points_set(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        amount: app_commands.Range[float, 0.0, 1_000_000_000.0],
        reason: str,
    ):
        if user.bot:
            await interaction.response.send_message(
                view=_v2_notice("Invalid User", "Points cannot be assigned to bot accounts.", okay=False),
                ephemeral=True,
            )
            return
        try:
            manager_allowed = await asyncio.to_thread(
                points.has_points_set_access, interaction.user
            )
        except Exception:
            logger.exception("Could not check Carry Manager access for points-set")
            manager_allowed = False
        if not manager_allowed:
            await interaction.response.send_message(
                view=_v2_notice(
                    "Points Access Required",
                    "Only administrators or members with a configured Carry Manager role can set point balances.",
                    okay=False,
                ),
                ephemeral=True,
            )
            return
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            await interaction.response.send_message(
                view=_v2_notice("Reason Required", "Enter a reason before setting a member's points.", okay=False),
                ephemeral=True,
            )
            return
        try:
            profile = await asyncio.to_thread(
                points.get_points_profile, interaction.guild.id, user.id, 1
            )
        except Exception:
            logger.exception("Could not preview a Points balance adjustment")
            await interaction.response.send_message(
                view=_v2_notice(
                    "Points Unavailable",
                    "The current balance could not be loaded, so this adjustment cannot be confirmed.",
                    okay=False,
                ),
                ephemeral=True,
            )
            return
        confirmation = _PointsSetConfirmationView(
            self, interaction.user, user, amount, clean_reason, profile.get("points", 0)
        )
        await interaction.response.send_message(view=confirmation, ephemeral=True)
        confirmation.message = await interaction.original_response()


    @app_commands.command(name="remove-user", description="Remove a member from the Points leaderboard")
    @app_commands.guild_only()
    @app_commands.describe(user="Member to remove from the leaderboard", reason="Optional reason for removal")
    async def remove_user(self, interaction: discord.Interaction, user: discord.Member, reason: str = None):
        if user.bot:
            await interaction.response.send_message("Bot accounts are not on the Points leaderboard.", ephemeral=True)
            return
        if not await self._allowed(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        clean_reason = reason.strip() if reason and reason.strip() else "Removed from the Points leaderboard."
        try:
            await asyncio.to_thread(
                points.remove_points_user, interaction.guild.id, user.id, _member_name(user),
                clean_reason, interaction.user.id, _member_name(interaction.user),
            )
        except Exception:
            logger.exception("Points leaderboard removal failed")
            await interaction.followup.send(
                view=_v2_notice("Removal Failed", "The user could not be removed from the leaderboard.", okay=False),
                ephemeral=True,
            )
            return
        await self._deliver_log(
            interaction.guild, "leaderboard_removed", user_id=user.id, username=_member_name(user),
            reason=clean_reason, actor_id=interaction.user.id, actor_name=_member_name(interaction.user),
        )
        await self._announce_public(
            interaction, "User Removed",
            f"{user.mention} has been removed from the Points leaderboard.\n"
            f"Reason: {discord.utils.escape_mentions(clean_reason)}\n"
            f"Changed by: {discord.utils.escape_markdown(_member_name(interaction.user))}",
        )
        await interaction.followup.send(
            view=_v2_notice("User Removed", "The member was removed from the Points leaderboard."),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _set_exclusion(self, interaction, user, excluded, reason):
        if user.bot:
            await interaction.response.send_message("Bot accounts cannot be excluded from Points.", ephemeral=True)
            return
        if not await self._allowed(interaction, manager_only=True):
            return
        await interaction.response.defer(ephemeral=True)
        clean_reason = reason.strip() if reason and reason.strip() else (
            "Excluded from automatic points." if excluded else "Included for automatic points again."
        )
        try:
            await asyncio.to_thread(
                points.set_user_excluded, interaction.guild.id, user.id, _member_name(user),
                excluded, clean_reason, interaction.user.id, _member_name(interaction.user),
            )
        except Exception:
            logger.exception("Points exclusion update failed")
            await interaction.followup.send(
                view=_v2_notice("Points Exclusion Not Updated", "The exclusion setting could not be saved.", okay=False),
                ephemeral=True,
            )
            return
        action = "excluded" if excluded else "included"
        await self._deliver_log(
            interaction.guild, action, user_id=user.id, username=_member_name(user),
            reason=clean_reason, actor_id=interaction.user.id, actor_name=_member_name(interaction.user),
        )
        await self._announce_public(
            interaction, "Automatic Points Exclusion Updated" if excluded else "Automatic Points Inclusion Updated",
            f"{user.mention} {'will no longer receive' if excluded else 'can receive'} automatic points.\n"
            "Their existing points balance was preserved.\n"
            f"Reason: {discord.utils.escape_mentions(clean_reason)}\n"
            f"Changed by: {discord.utils.escape_markdown(_member_name(interaction.user))}",
        )
        await interaction.followup.send(
            view=_v2_notice(
                "Automatic Points Exclusion Updated",
                "The member's automatic-points eligibility was updated. Their existing balance was preserved.",
            ),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="exclude", description="Exclude a member from earning automatic points")
    @app_commands.guild_only()
    @app_commands.describe(user="Member to exclude", reason="Optional reason for exclusion")
    async def exclude_user(self, interaction: discord.Interaction, user: discord.Member, reason: str = None):
        await self._set_exclusion(interaction, user, True, reason)

    @app_commands.command(name="include", description="Allow a previously excluded member to earn automatic points again")
    @app_commands.guild_only()
    @app_commands.describe(user="Member to include again", reason="Optional reason for inclusion")
    async def include_user(self, interaction: discord.Interaction, user: discord.Member, reason: str = None):
        await self._set_exclusion(interaction, user, False, reason)

    async def _deliver_log(self, guild, action, _raise_errors=False, operation_id=None, **fields):
        try:
            config = await asyncio.to_thread(points.get_points_config, guild.id)
            logging_config = config.get("logging") or {}
            if not logging_config.get("enabled") or action not in logging_config.get("events", []):
                return
            channel_id = logging_config.get("channel_id")
            if not channel_id:
                return
            channel = self.bot.get_channel(int(channel_id))
            if channel is None:
                channel = await self.bot.fetch_channel(int(channel_id))
            title, accent = LOG_PRESENTATION.get(action, ("Points Activity", discord.Color.blurple()))
            lines = []
            if fields.get("user_id"):
                lines.append(f"User: <@{fields['user_id']}> ({fields['user_id']})")
            elif fields.get("username"):
                lines.append(f"Member: {discord.utils.escape_markdown(str(fields['username']))}")
            if fields.get("amount") is not None:
                lines.append(f"Points: {float(fields.get('amount') or 0):+g}")
            if fields.get("points_after") is not None:
                lines.append(f"Balance after: {float(fields['points_after']):g}")
            if fields.get("gamemode"):
                lines.append(f"Gamemode: {discord.utils.escape_markdown(str(fields['gamemode']))}")
            if fields.get("ticket_number"):
                lines.append(f"Ticket: {fields['ticket_number']}")
            if fields.get("thread_id"):
                lines.append(f"Thread: <#{fields['thread_id']}>")
            if fields.get("actor_id"):
                lines.append(f"Performed by: <@{fields['actor_id']}> ({fields['actor_id']})")
            elif fields.get("actor_name"):
                lines.append(f"Source: {discord.utils.escape_markdown(str(fields['actor_name']))}")
            if fields.get("reason"):
                lines.append("Reason: " + discord.utils.escape_mentions(str(fields["reason"]))[:500])
            if fields.get("details"):
                lines.append("Details: " + discord.utils.escape_mentions(str(fields["details"]))[:700])
            lines.append(f"Time: <t:{int(discord.utils.utcnow().timestamp())}:F>")
            view = discord.ui.LayoutView(timeout=None)
            container = discord.ui.Container(accent_color=accent)
            container.add_item(discord.ui.TextDisplay("## " + title))
            container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay("\n".join(lines) or "A Points system event occurred."))
            container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay("-# Carry Ticket Bot • Points Audit Log"))
            view.add_item(container)
            send_kwargs = {"view": view, "allowed_mentions": discord.AllowedMentions.none()}\n            if operation_id:\n                # Discord nonce deduplication is temporary, not a durable receipt.\n                send_kwargs["nonce"] = hashlib.sha256(str(operation_id).encode("utf-8")).hexdigest()[:24]\n            await channel.send(**send_kwargs)
        except Exception:
            logger.exception("Could not deliver Points Components V2 log for action=%s", action)
            if _raise_errors:
                raise

    async def _record_and_log(self, guild, action, **fields):
        try:
            await asyncio.to_thread(
                points.record_event, guild.id, action,
                user_id=fields.get("user_id"), username=fields.get("username"),
                amount=fields.get("amount", 0), points_after=fields.get("points_after"),
                reason=fields.get("reason"), actor_id=fields.get("actor_id"),
                actor_name=fields.get("actor_name", "Automation"),
                ticket_number=fields.get("ticket_number"), thread_id=fields.get("thread_id"),
                details=fields.get("details"),
            )
        except Exception:
            logger.exception("Could not persist Points automation audit event=%s", action)
        await self._deliver_log(guild, action, **fields)

    def _thread_name(self, template, message, ticket_number=None, gamemode=None):
        author = discord.utils.escape_markdown(_member_name(message.author))[:45]
        values = _SafeThreadName(
            author=author,
            ticket_number=str(ticket_number or f"message-{message.id}"),
            gamemode=discord.utils.escape_markdown(str(gamemode or ""))[:40],
            channel=discord.utils.escape_markdown(str(message.channel.name))[:40],
        )
        try:
            name = str(template or "{author} - {ticket_number}").format_map(values)
        except Exception:
            name = f"{author} - {ticket_number or message.id}"
        return (name.strip() or f"Carry request {message.id}")[:100]

    async def _create_thread(self, message, template, ticket_number=None, gamemode=None):
        name = self._thread_name(template, message, ticket_number, gamemode)
        try:
            return await message.create_thread(name=name, auto_archive_duration=10080)
        except Exception as error:
            logger.exception("Points thread automation failed in channel=%s", message.channel.id)
            await self._record_and_log(
                message.guild, "thread_failed", user_id=message.author.id,
                username=_member_name(message.author), ticket_number=ticket_number,
                details=f"Could not create '{name}': {type(error).__name__}: {error}",
            )
            return None

    async def _handle_format_checker(self, message, config):
        checker = config.get("format_checker") or {}
        exempt_roles = {str(role_id) for role_id in checker.get("exempt_role_ids", [])}
        member_roles = {str(role.id) for role in getattr(message.author, "roles", [])}
        if exempt_roles.intersection(member_roles):
            # Exempt members bypass format validation, but their posts still
            # follow the Format Checker thread-creation path. They never enter
            # gamemode parsing or automatic point awarding.
            thread_config = config.get("thread_automation") or {}
            thread = await self._create_thread(
                message, thread_config.get("thread_name")
            )
            if thread:
                await self._record_and_log(
                    message.guild, "thread_created",
                    user_id=message.author.id,
                    username=_member_name(message.author),
                    thread_id=thread.id,
                    details=(
                        f"Created for a Format Checker-exempt member in "
                        f"#{message.channel.name}; format validation was bypassed."
                    ),
                )
            await self._record_and_log(
                message.guild, "automatic_skipped",
                user_id=message.author.id,
                username=_member_name(message.author),
                thread_id=thread.id if thread else None,
                reason="Member has a role exempt from Format Checker enforcement.",
                details=(
                    "The post was exempt from format validation. "
                    "Thread creation was attempted, but automatic points were not awarded."
                ),
            )
            return

        # Discord keeps files attached to the original message when that
        # message is used as a thread starter. Allow file-only submissions to
        # create a thread, but do not treat them as a valid points submission.
        attachments = list(getattr(message, "attachments", []) or [])
        if not (message.content or "").strip() and attachments:
            thread = await self._create_thread(
                message, (config.get("thread_automation") or {}).get("thread_name")
            )
            if thread:
                try:
                    await thread.send(
                        view=_v2_notice(
                            "Attachments Received",
                            "This thread was created from an attachment-only submission. "
                            "The original files are available in the thread starter message. "
                            "Automatic points were not awarded because the required Format Checker text was not provided.",
                            okay=False,
                        ),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException:
                    logger.exception(
                        "Could not post attachment-only submission note for message=%s",
                        message.id,
                    )
                await self._record_and_log(
                    message.guild, "thread_created",
                    user_id=message.author.id,
                    username=_member_name(message.author),
                    thread_id=thread.id,
                    details=(
                        f"Created from an attachment-only Format Checker submission "
                        f"in #{message.channel.name}; {len(attachments)} attachment(s) "
                        "were retained on the thread starter. No automatic points were awarded."
                    ),
                )
            await self._record_and_log(
                message.guild, "automatic_skipped",
                user_id=message.author.id,
                username=_member_name(message.author),
                thread_id=thread.id if thread else None,
                reason="Attachment-only submission; required Format Checker text was not provided.",
                details="Thread creation was attempted, but attachment-only submissions are not eligible for automatic points.",
            )
            return

        parsed, error = points.validate_format(message.content)
        if error:
            deleted = False
            try:
                await message.delete()
                deleted = True
            except discord.HTTPException:
                logger.exception("Could not delete invalid Format Checker message=%s", message.id)
            await self._record_and_log(
                message.guild, "format_rejected", user_id=message.author.id,
                username=_member_name(message.author), reason=error,
                details=f"Invalid Format Checker post in #{message.channel.name}; message {message.id}; deleted={deleted}",
            )
            try:
                outcome = "was removed" if deleted else "could not be removed automatically"
                await message.channel.send(
                    view=_v2_notice(
                        "Incorrect Carry Format",
                        f"{message.author.mention}, your submission did not match the required format and {outcome}.\n"
                        f"Correction: {error}\n\nInclude sections 1, 2, 3, and 4. Notes are optional.",
                        okay=False,
                    ),
                    delete_after=20,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.exception("Could not send Format Checker correction message")
            return

        thread = await self._create_thread(
            message, (config.get("thread_automation") or {}).get("thread_name"),
            parsed["ticket_number"], parsed["gamemode"],
        )
        if thread:
            await self._record_and_log(
                message.guild, "thread_created", user_id=message.author.id,
                username=_member_name(message.author), ticket_number=parsed["ticket_number"],
                thread_id=thread.id, gamemode=parsed["gamemode"],
                details="Thread created after the Format Checker passed.",
            )
        await self._record_and_log(
            message.guild, "format_passed", user_id=message.author.id,
            username=_member_name(message.author), ticket_number=parsed["ticket_number"],
            thread_id=thread.id if thread else None, gamemode=parsed["gamemode"],
            details=(
                f"Validated sections 1-4; notes={'present' if parsed['notes'] else 'empty'}; "
                f"attachments={len(attachments)}."
            ),
        )

        if not thread:
            await self._record_and_log(
                message.guild, "automatic_skipped",
                user_id=message.author.id, username=_member_name(message.author),
                ticket_number=parsed["ticket_number"], gamemode=parsed["gamemode"],
                reason="The Format Checker passed, but a thread could not be created. Automatic points were not awarded.",
                details="Automatic points processing begins only after the submission thread has been created.",
            )
            return

        rule = points.find_gamemode_reward(
            config, parsed["gamemode"], len(parsed["recipients"])
        )
        reward_type = "gamemode"
        if rule is None:
            # If section 3 is not an exact gamemode match, allow a configured
            # phrase rule to match anywhere in the gamemode text. The recipients
            # remain the unique Carry Team mentions parsed from section 1.
            phrase_rule = points.find_phrase_reward(config, parsed["gamemode"])
            if phrase_rule is not None:
                rule = {**phrase_rule, "min_players": 1}
                reward_type = "phrase"
            else:
                await self._record_and_log(
                    message.guild, "automatic_skipped", user_id=message.author.id,
                    username=_member_name(message.author), ticket_number=parsed["ticket_number"],
                    thread_id=thread.id if thread else None, gamemode=parsed["gamemode"],
                    reason=f"Gamemode '{parsed['gamemode']}' is not configured in the Points dashboard.",
                    details="Format passed, but no automatic points were awarded.",
                )
                return

        usernames = {}
        for user_id in parsed["recipients"]:
            member = message.guild.get_member(int(user_id))
            usernames[user_id] = _member_name(member) if member else user_id
        try:
            result = await asyncio.to_thread(
                points.award_auto_points,
                message.guild.id, parsed["ticket_number"], parsed["gamemode"],
                parsed["recipients"], rule["points"],
                rule.get("reason") or (
                    f"Automatic phrase reward: {rule['text']}" if reward_type == "phrase"
                    else f"Automatic {rule['text']} points"
                ),
                usernames, thread.id if thread else None,
                submission_id=str(message.id),
            )
        except Exception as error:
            await self._record_and_log(
                message.guild, "automatic_skipped", ticket_number=parsed["ticket_number"],
                thread_id=thread.id if thread else None, gamemode=parsed["gamemode"],
                reason="The award could not be safely saved.",
                details=f"{type(error).__name__}: {error}",
            )
            return
        if result.get("duplicate"):
            await self._record_and_log(
                message.guild, "duplicate_ticket", ticket_number=parsed["ticket_number"],
                thread_id=thread.id if thread else None, gamemode=parsed["gamemode"],
                details="This ticket number has already been processed; no second award was made.",
            )
            return
        await self._post_automatic_award_summary(
            thread, parsed["ticket_number"], parsed["gamemode"], rule["points"],
            result.get("awarded", []), result.get("excluded", []),
        )
        if result.get("awarded"):
            recipients = ", ".join(f"<@{user_id}>" for user_id in result["awarded"])
            await self._deliver_log(
                message.guild, "automatic_awarded", username=recipients,
                amount=rule["points"], reason=rule.get("reason") or (
                    f"Automatic phrase reward: {rule['text']}" if reward_type == "phrase"
                    else f"Automatic {rule['text']} points"
                ),
                ticket_number=parsed["ticket_number"], thread_id=thread.id if thread else None,
                gamemode=parsed["gamemode"], actor_name="Format Checker",
                details=(
                    f"Awarded {rule['points']:+g} points per person for a phrase match "
                    f"({rule['text']}) across {len(parsed['recipients'])} section 1 recipient(s)."
                    if reward_type == "phrase" else
                    f"Awarded {rule['points']:+g} points per person using the "
                    f"{rule['min_players']}+ player tier ({len(parsed['recipients'])} pinged)."
                ),
            )
        if result.get("excluded"):
            await self._record_and_log(
                message.guild, "automatic_skipped", ticket_number=parsed["ticket_number"],
                thread_id=thread.id if thread else None, gamemode=parsed["gamemode"],
                reason="One or more recipients are excluded from automatic points.",
                details="Excluded user IDs: " + ", ".join(result["excluded"]),
            )

    async def _handle_phrase_reward(self, message, config):
        """Award the message author when a configured phrase appears outside a case submission."""
        content = str(message.content or "")
        first_line = next((line.strip() for line in content.splitlines() if line.strip()), "")
        # Numbered submissions use the existing case/gamemode reward path instead.
        if first_line.startswith("1."):
            return
        rule = points.find_phrase_reward(config, content)
        if rule is None:
            return
        try:
            result = await asyncio.to_thread(
                points.award_auto_points,
                message.guild.id, str(message.id), rule["text"],
                [str(message.author.id)], rule["points"],
                rule.get("reason") or f"Automatic phrase reward: {rule['text']}",
                {str(message.author.id): _member_name(message.author)}, None,
            )
        except Exception:
            logger.exception("Non-case phrase reward failed for message=%s", message.id)
            await self._record_and_log(
                message.guild, "automatic_skipped",
                user_id=message.author.id, username=_member_name(message.author),
                gamemode=rule["text"], reason="The phrase reward could not be safely saved.",
                details=f"Message {message.id}; no points were confirmed.",
            )
            return
        if result.get("duplicate") or not result.get("awarded"):
            return
        await self._deliver_log(
            message.guild, "automatic_awarded",
            user_id=message.author.id, username=_member_name(message.author),
            amount=rule["points"], reason=rule.get("reason") or f"Automatic phrase reward: {rule['text']}",
            gamemode=rule["text"], actor_name="Phrase Reward",
            details=f"Matched phrase in message {message.id} in #{message.channel.name}.",
        )
        try:
            await message.channel.send(
                view=_v2_notice(
                    "✨ Automatic Points Awarded" if float(rule["points"]) >= 0 else "⚠️ Automatic Points Deducted",
                    f"{message.author.mention} {'received' if float(rule['points']) >= 0 else 'lost'} "
                    f"**{float(rule['points']):+g} points** "
                    f"for matching **{discord.utils.escape_markdown(rule['text'])}**.",
                ),
                allowed_mentions=discord.AllowedMentions.none(),
                reference=message,
                mention_author=False,
            )
        except discord.HTTPException:
            logger.exception("Could not announce phrase reward for message=%s", message.id)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or isinstance(message.channel, discord.Thread):
            return
        try:
            config = await asyncio.to_thread(points.get_points_config, message.guild.id)
        except Exception:
            logger.exception("Could not load Points settings for message automation")
            return

        checker = config.get("format_checker") or {}
        checker_channels = {str(value) for value in checker.get("channel_ids", [])}
        if checker.get("enabled") and str(message.channel.id) in checker_channels:
            if not self.bot.intents.message_content:
                logger.warning("Format Checker is enabled but Message Content Intent is disabled.")
                return
            await self._handle_phrase_reward(message, config)
            await self._handle_format_checker(message, config)
            return

        automation = config.get("thread_automation") or {}
        channel_ids = {str(value) for value in automation.get("channel_ids", [])}
        if not automation.get("enabled") or str(message.channel.id) not in channel_ids:
            return
        thread = await self._create_thread(message, automation.get("thread_name"))
        if thread:
            await self._record_and_log(
                message.guild, "thread_created", user_id=message.author.id,
                username=_member_name(message.author), thread_id=thread.id,
                details=f"Created from message {message.id} in #{message.channel.name}; auto-archives after one week of inactivity.",
            )

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread):
        if before.archived or not after.archived or not after.guild:
            return
        try:
            config = await asyncio.to_thread(points.get_points_config, after.guild.id)
        except Exception:
            logger.exception("Could not load Points config for thread archive event")
            return
        thread_cfg = config.get("thread_automation") or {}
        checker_cfg = config.get("format_checker") or {}
        tracked_parent_ids = {
            str(value) for value in (
                list(thread_cfg.get("channel_ids", [])) + list(checker_cfg.get("channel_ids", []))
            )
        }
        if str(after.parent_id) not in tracked_parent_ids:
            return
        await self._record_and_log(
            after.guild, "thread_archived", thread_id=after.id,
            details=f"Automation thread '{after.name}' was archived.",
        )

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.bot.intents.message_content:
            for guild in self.bot.guilds:
                try:
                    config = await asyncio.to_thread(points.get_points_config, guild.id)
                except Exception:
                    continue
                if (config.get("format_checker") or {}).get("enabled"):
                    logger.warning("Format Checker is enabled for guild=%s but Message Content Intent is disabled.", guild.id)


async def setup(bot):
    await bot.add_cog(PointsCog(bot))
