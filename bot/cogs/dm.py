"""/dm: administrators message one member as the bot, using dashboard presets."""
import asyncio
import io
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands

from utils import audit, dm_presets, storage
from utils.access import is_admin

logger = logging.getLogger("dm")
MAX_IMAGE_BYTES = 8 * 1024 * 1024
COOLDOWN_SECONDS = 10
NO_PINGS = discord.AllowedMentions.none()


def may_use(user):
    permissions = getattr(user, "guild_permissions", None)
    return bool(is_admin(user.id) or (permissions and permissions.administrator))


async def load(function, *args):
    # A form must open within 3 seconds, so never wait long on the database.
    return await asyncio.wait_for(asyncio.to_thread(function, *args), timeout=2)


def build_embed(guild, title, message, image_name=None):
    embed = discord.Embed(title=title, description=message, color=discord.Color.orange())
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
    if image_name:
        embed.set_image(url=f"attachment://{image_name}")
    return embed


class AdminView(discord.ui.View):
    def __init__(self, cog, admin_id, target, ticket):
        super().__init__(timeout=600)
        self.cog, self.admin_id, self.target, self.ticket = cog, admin_id, target, ticket

    async def interaction_check(self, interaction):
        if interaction.user.id == self.admin_id and may_use(interaction.user):
            return True
        await interaction.response.send_message("You can't use this.", ephemeral=True)
        return False

    async def on_error(self, interaction, error, item):
        logger.error("/dm control failed", exc_info=error)
        text = "Something went wrong. Please run /dm again."
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def open_form(self, interaction, saved=None):
        presets = await load(dm_presets.get_presets)
        if not presets:
            await interaction.response.send_message(
                "No titles yet. Add one on the dashboard: Access Control → DM Messages.",
                ephemeral=True)
            return
        await interaction.response.send_modal(DMForm(self, presets, saved))


class StartView(AdminView):
    @discord.ui.button(label="New message", style=discord.ButtonStyle.primary)
    async def new(self, interaction, button):
        await self.open_form(interaction)

    @discord.ui.button(label="Saved inputs", style=discord.ButtonStyle.secondary)
    async def saved(self, interaction, button):
        items = await load(dm_presets.get_saved, self.admin_id)
        if not items:
            await interaction.response.send_message("You have no saved inputs yet.", ephemeral=True)
            return
        view = SavedView(self.cog, self.admin_id, self.target, self.ticket)
        view.fill(items)
        await interaction.response.edit_message(content="Your saved inputs:", view=view)


class SavedView(AdminView):
    def fill(self, items):
        self.items_by_id = {i["id"]: i for i in items}
        for placeholder, callback in (("Use a saved input", self.use),
                                      ("Delete a saved input", self.delete)):
            options = [discord.SelectOption(label=" ".join(i["message"].split())[:100], value=i["id"])
                       for i in items]
            select = discord.ui.Select(placeholder=placeholder, options=options)
            select.callback = self.bind(select, callback)
            self.add_item(select)

    def bind(self, select, callback):
        async def run(interaction):
            await callback(interaction, select.values[0])
        return run

    async def use(self, interaction, saved_id):
        await self.open_form(interaction, self.items_by_id.get(saved_id))

    async def delete(self, interaction, saved_id):
        await load(dm_presets.delete_saved, self.admin_id, saved_id)
        await interaction.response.edit_message(
            content="Deleted.", view=StartView(self.cog, self.admin_id, self.target, self.ticket))


class DMForm(discord.ui.Modal):
    def __init__(self, origin, presets, saved=None):
        super().__init__(title="Send a message", timeout=900)
        self.origin = origin
        chosen = saved["preset_id"] if saved else None
        self.title_select = discord.ui.Select(options=[
            discord.SelectOption(
                label=p["title"], value=p["id"], default=p["id"] == chosen,
                description=": ".join(x for x in (p["group"], p["description"]) if x)[:100] or None)
            for p in presets])
        self.message = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=dm_presets.MAX_MESSAGE,
            default=saved["message"] if saved else None)
        self.image = discord.ui.FileUpload(required=False, max_values=1)
        self.add_item(discord.ui.Label(text="Title", component=self.title_select))
        self.add_item(discord.ui.Label(text="Message", component=self.message))
        self.add_item(discord.ui.Label(text="Image (optional)", component=self.image))

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)

        async def reply(text):
            await interaction.followup.send(text, ephemeral=True)

        origin = self.origin
        if not may_use(interaction.user):
            return await reply("You can't use this.")
        presets = await load(dm_presets.get_presets)
        preset = next((p for p in presets if p["id"] == self.title_select.values[0]), None)
        if not preset:
            return await reply("That title was removed. Run /dm again.")
        message = self.message.value.strip()
        if not message:
            return await reply("The message can't be empty.")
        image = None
        if self.image.values:
            upload = self.image.values[0]
            extension = upload.filename.rsplit(".", 1)[-1].lower()
            if extension not in {"png", "jpg", "jpeg", "gif", "webp"} or upload.size > MAX_IMAGE_BYTES:
                return await reply("Use a PNG, JPG, GIF or WEBP image under 8 MB.")
            image = (f"image.{extension}", await upload.read())
        view = PreviewView(origin.cog, origin.admin_id, origin.target, origin.ticket)
        view.preset, view.message, view.image = preset, message, image
        await interaction.followup.send(
            f"Preview for {origin.target.mention}:", view=view, ephemeral=True,
            allowed_mentions=NO_PINGS, **view.payload(interaction.guild))

    async def on_error(self, interaction, error):
        logger.error("/dm form failed", exc_info=error)
        await interaction.followup.send("Something went wrong. Please run /dm again.", ephemeral=True)


class PreviewView(AdminView):
    def payload(self, guild):
        name = self.image[0] if self.image else None
        kwargs = {"embed": build_embed(guild, self.preset["title"], self.message, name)}
        if self.image:
            kwargs["file"] = discord.File(io.BytesIO(self.image[1]), filename=name)
        return kwargs

    @discord.ui.button(label="Send", style=discord.ButtonStyle.success)
    async def send(self, interaction, button):
        wait = self.cog.claim_send(self.admin_id)
        if wait:
            await interaction.response.send_message(
                f"Please wait {wait}s before sending again.", ephemeral=True)
            return
        self.stop()  # one send per preview
        await interaction.response.edit_message(content="Sending…", view=None)
        result = await self.deliver(interaction.guild)
        await interaction.edit_original_response(content=result[1], allowed_mentions=NO_PINGS)
        try:
            await asyncio.to_thread(
                self.cog.record, self.admin_id, self.target.id, self.preset["title"],
                self.message, self.image[0] if self.image else None, result[0])
        except Exception:
            logger.exception("Could not log /dm send")

    async def deliver(self, guild):
        """Return (log result, text for the admin)."""
        target = self.target
        try:
            await target.send(**self.payload(guild))
            return "dm", f"Sent to {target.mention} by DM."
        except discord.Forbidden:
            reason = f"{target.mention} has DMs closed or has blocked the bot."
        except discord.HTTPException:
            logger.exception("/dm delivery failed")
            return "failed", f"Discord rejected the message to {target.mention}. Try again later."
        ticket = self.ticket
        if ticket is None:
            return "failed", reason + " Nothing was sent."
        is_ticket = await asyncio.to_thread(storage.is_ticket_channel, ticket.id)
        if not is_ticket or not ticket.permissions_for(target).view_channel:
            return "failed", reason + " That channel isn't a ticket they can see, so nothing was sent."
        try:
            await ticket.send(content=target.mention, **self.payload(guild),
                              allowed_mentions=discord.AllowedMentions(
                                  everyone=False, roles=False, users=[target]))
        except discord.HTTPException:
            logger.exception("/dm ticket fallback failed")
            return "failed", reason + " Posting in the ticket also failed."
        return "ticket", reason + f" Posted in {ticket.mention} instead."

    @discord.ui.button(label="Save input", style=discord.ButtonStyle.secondary)
    async def save(self, interaction, button):
        try:
            await load(dm_presets.add_saved, self.admin_id, self.preset["id"], self.message)
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        button.disabled, button.label = True, "Saved"
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(
            content="Cancelled.", embed=None, attachments=[], view=None)


class DirectMessage(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._last_send = {}

    def claim_send(self, admin_id):
        """Return seconds left on the cooldown, or 0 after claiming a send."""
        now = time.monotonic()
        left = self._last_send.get(admin_id, -COOLDOWN_SECONDS) + COOLDOWN_SECONDS - now
        if left > 0:
            return int(left) + 1
        self._last_send[admin_id] = now
        return 0

    def record(self, admin_id, target_id, title, message, image, result):
        dm_presets.log_send(admin_id=str(admin_id), target_id=str(target_id), title=title,
                            message=message, image=image, result=result)
        audit.emit_event(self.bot, "dm_sent", admin_id, target_id=str(target_id),
                         title=title, result=result)

    @app_commands.command(name="dm", description="Send a member a message as the bot")
    @app_commands.describe(user="Who gets the message",
                           ticket="Their ticket, used if their DMs are closed")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def dm(self, interaction: discord.Interaction, user: discord.Member,
                 ticket: discord.TextChannel | None = None):
        if not may_use(interaction.user):
            await interaction.response.send_message("Administrators only.", ephemeral=True)
            return
        if user.bot:
            await interaction.response.send_message("Bots can't be messaged.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"DM to {user.mention}", view=StartView(self, interaction.user.id, user, ticket),
            ephemeral=True, allowed_mentions=NO_PINGS)


async def setup(bot):
    await bot.add_cog(DirectMessage(bot))
