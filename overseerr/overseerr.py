import aiohttp
from redbot.core import commands, Config, app_commands # type: ignore
from redbot.core.bot import Red # type: ignore
import asyncio
import json
import urllib.parse
import discord # type: ignore

class Overseerr(commands.Cog):
    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=3467367746)
        default_global = {
            "overseerr_url": None,
            "overseerr_api_key": None,
            "admin_role_name": "Overseerr Admin"
        }
        self.config.register_global(**default_global)

    @commands.hybrid_command(name="seturl")
    @app_commands.guild_only()
    @app_commands.describe(url="The URL of your Overseerr instance")
    @commands.admin()
    async def set_url(self, ctx: commands.Context, url: str):
        """Set the Overseerr URL."""
        url = url.rstrip('/')
        await self.config.overseerr_url.set(url)
        await ctx.send(f"Overseerr URL set to: {url}")

    @commands.hybrid_command(name="setapikey")
    @app_commands.guild_only()
    @app_commands.describe(api_key="Your Overseerr API key")
    @commands.admin()
    async def set_apikey(self, ctx: commands.Context, api_key: str):
        """Set the Overseerr API key."""
        await self.config.overseerr_api_key.set(api_key)
        await ctx.send("Overseerr API key has been set.")

    @commands.hybrid_command(name="setadminrole")
    @app_commands.guild_only()
    @app_commands.describe(role_name="The name of the admin role")
    @commands.admin()
    async def set_adminrole(self, ctx: commands.Context, *, role_name: str):
        """Set the admin role name for Overseerr approvals."""
        await self.config.admin_role_name.set(role_name)
        await ctx.send(f"Admin role for Overseerr approvals set to: {role_name}")

    @commands.hybrid_command(name="request")
    @app_commands.guild_only()
    @app_commands.describe(query="The name of the movie or TV show to search for")
    async def request(self, ctx: commands.Context, *, query: str):
        """Search and request a movie or TV show on Overseerr."""
        overseerr_url = await self.config.overseerr_url()
        overseerr_api_key = await self.config.overseerr_api_key()

        if not overseerr_url or not overseerr_api_key:
            await ctx.send("Overseerr is not configured. Please ask an admin to set it up using `/seturl` and `/setapikey`.", ephemeral=True)
            return

        search_url = f"{overseerr_url}/api/v1/search"
        headers = {
            "X-Api-Key": overseerr_api_key,
            "Content-Type": "application/json"
        }

        # Send initial response
        initial_message = await ctx.send("Searching...")

        async with aiohttp.ClientSession() as session:
            async with session.get(search_url, headers=headers, params={"query": query}) as resp:
                if resp.status != 200:
                    await initial_message.edit(content=f"Error from Overseerr API: {resp.status}")
                    return
                
                try:
                    search_results = await resp.json()
                except Exception as e:
                    await initial_message.edit(content=f"Failed to parse JSON: {e}")
                    return

        if 'results' not in search_results:
            await initial_message.edit(content=f"No results found for '{query}'. API Response: {search_results}")
            return

        # Search also returns people; only movies and TV can be requested
        results = [r for r in search_results['results'] if r.get('mediaType') in ('movie', 'tv')][:25]  # Discord limit is 25 options
        if not results:
            await initial_message.edit(content=f"No results found for '{query}'.")
            return

        # Create select menu for results
        options = []
        for i, result in enumerate(results):
            media_type = result['mediaType']
            title = result.get('title') or result.get('name', 'Unknown')  # TV results use name/firstAirDate
            release_date = result.get('releaseDate') or result.get('firstAirDate') or 'N/A'
            status = await self.get_media_status(result['id'], media_type)
            
            # Truncate description if needed (Discord has a 100-character limit for option descriptions)
            description = f"[{media_type.upper()}] ({release_date}) - {status}"
            if len(description) > 100:
                description = description[:97] + "..."
                
            options.append(
                discord.SelectOption(
                    label=title[:100],  # Discord has a 100-character limit for labels
                    description=description,
                    value=str(i)
                )
            )

        select = discord.ui.Select(
            placeholder="Choose a title to request...",
            options=options,
            custom_id="media_select"
        )

        async def select_callback(select_interaction: discord.Interaction):
            if select_interaction.user != ctx.author:
                await select_interaction.response.send_message("This menu is not for you!", ephemeral=True)
                return

            selected_index = int(select_interaction.data['values'][0])
            selected_result = results[selected_index]
            media_type = selected_result['mediaType']
            title = selected_result.get('title') or selected_result.get('name', 'Unknown')

            # Check if the media is already available or requested
            status = await self.get_media_status(selected_result['id'], media_type)
            if status.startswith("Available"):
                await select_interaction.response.send_message(
                    f"'{title}' is already available. No need to request!",
                    ephemeral=True
                )
                return
            # For TV, let Overseerr deduplicate individual seasons below.
            elif media_type == 'movie' and "Requested" in status:
                await select_interaction.response.send_message(
                    f"'{title}' has already been requested. No need to request again!",
                    ephemeral=True
                )
                return

            # Make the request
            request_url = f"{overseerr_url}/api/v1/request"
            request_data = {
                "mediaId": selected_result['id'],
                "mediaType": media_type,
                "is4k": False  # Overseerr only matches existing requests with the same is4k
            }
            if media_type == 'tv':
                request_data["seasons"] = "all"  # Overseerr requires seasons for TV

            async with aiohttp.ClientSession() as session:
                async with session.post(request_url, headers=headers, json=request_data) as resp:
                    if resp.status in (200, 201):  # Overseerr answers 201 Created
                        response_data = await resp.json()
                        request_id = response_data.get('id')
                        await select_interaction.response.send_message(
                            f"Successfully requested {media_type} '{title}'! Request ID: {request_id}"
                        )
                        return
                    if media_type == 'tv' and resp.status == 202:
                        # Overseerr and Seerr use 202 for a no-seasons result.
                        try:
                            details = await resp.json()
                        except (aiohttp.ContentTypeError, ValueError):
                            details = None
                        if isinstance(details, dict) and details.get('message') == "No seasons available to request":
                            await select_interaction.response.send_message(
                                f"No additional seasons of '{title}' are available to request.",
                                ephemeral=True
                            )
                            return
                    await select_interaction.response.send_message(
                        f"Failed to request {media_type} '{title}'. Please try again later.",
                        ephemeral=True
                    )

        select.callback = select_callback
        view = discord.ui.View()
        view.add_item(select)
        await initial_message.edit(content="Search results:", view=view)

    @commands.hybrid_command(name="approve")
    @app_commands.guild_only()
    @commands.guild_only()
    @app_commands.describe(request_id="The ID of the request to approve")
    async def approve(self, ctx: commands.Context, request_id: int):
        """Approve a request on Overseerr."""
        admin_role_name = await self.config.admin_role_name()
        if not any(role.name == admin_role_name for role in ctx.author.roles):
            await ctx.send(f"You need the '{admin_role_name}' role to approve requests.", ephemeral=True)
            return

        overseerr_url = await self.config.overseerr_url()
        overseerr_api_key = await self.config.overseerr_api_key()
        
        if not overseerr_url or not overseerr_api_key:
            await ctx.send("Overseerr is not configured. Please ask an admin to set it up using `/seturl` and `/setapikey`.", ephemeral=True)
            return

        approve_url = f"{overseerr_url}/api/v1/request/{request_id}/approve"
        headers = {
            "X-Api-Key": overseerr_api_key,
            "Content-Type": "application/json"
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(approve_url, headers=headers) as resp:
                if resp.status == 200:
                    await ctx.send(f"Request {request_id} has been approved!")
                else:
                    await ctx.send(f"Failed to approve request {request_id}. Please check the request ID and try again.", ephemeral=True)

    async def get_media_status(self, media_id, media_type):
        overseerr_url = await self.config.overseerr_url()
        overseerr_api_key = await self.config.overseerr_api_key()
        url = f"{overseerr_url}/api/v1/{'movie' if media_type == 'movie' else 'tv'}/{media_id}"
        headers = {"X-Api-Key": overseerr_api_key}
        
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    media_info = data.get('mediaInfo') or {}  # null when Overseerr has no record yet
                    # MediaStatus: 4 = PARTIALLY_AVAILABLE, 5 = AVAILABLE
                    status = {5: "Available", 4: "Partially Available"}.get(media_info.get('status'), "Not Available")
                    # Request status 1 = PENDING, 2 = APPROVED. Declined/failed ones shouldn't block a new request,
                    # and Overseerr skips already requested seasons when a partially available show is requested again.
                    active = [r for r in media_info.get('requests') or [] if r.get('status') in (1, 2) and not r.get('is4k')]
                    if active and status != "Partially Available":
                        status += " (Requested)"
                    return status
                return "Status Unknown"
