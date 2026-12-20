# Overseerr Cog for Red Discord Bot

This cog allows interaction with [Overseerr](https://overseerr.dev/) directly from Discord. Users can search for movies or TV shows, request them, and manually approve pending requests if they have the configured Discord role. It's designed for servers with Overseerr set up for managing media requests. Supports both traditional prefix commands and slash commands.

## Installation

To install this cog, follow these steps:

1. Ensure you have Red-DiscordBot 3.5 or later installed.
2. Add the repository to your bot:

   ```
   [p]repo add Pac-cogs https://github.com/pacnpal/Pac-cogs
   ```

3. Install the Overseerr cog:

   ```
   [p]cog install Pac-cogs overseerr
   ```

4. Load the cog:

   ```
   [p]load overseerr
   ```

5. (Optional) Enable the slash commands:

   ```
   [p]slash enablecog overseerr
   [p]slash sync
   ```

Replace `[p]` with your bot's prefix.

## Setup

Before using the cog, you need to configure it. You can use either prefix commands or slash commands. The URL, API key and admin role name are global: one Overseerr instance is shared by every server the bot is in.

1. Set the Overseerr URL:
    ```
    [p]seturl https://your.overseerr.instance 
    ```
    or
    ```
    /seturl https://your.overseerr.instance
    ```

2. Set the Overseerr API key:
    ```
    [p]setapikey your_api_key
    ```
    or
    ```
    /setapikey your_api_key
    ```
    The cog doesn't delete the prefix command's message, so delete it yourself or use the slash command, which doesn't show the key to others.

3. (Optional) Set the name of the Discord role allowed to use the manual approval command. The default is `Overseerr Admin`:
    ```
    [p]setadminrole Media Approvers
    ```
    or
    ```
    /setadminrole Media Approvers
    ```

## Usage

### Requesting Media

To search for and request media:

```
[p]request Movie/TV Show Name
```
or
```
/request Movie/TV Show Name
```

This will:
1. Search for the media on Overseerr
2. Display an interactive select menu with up to 25 movie and TV results (people in the search results are left out)
3. Show media type, release date, and current status (Available/Partially Available/Not Available/Requested) for each result
4. Allow you to select the desired title from the menu
5. Automatically check if the media is already available or requested before submitting a new request

TV requests ask for every season, and Overseerr skips any season that's already available or already requested. If someone has requested season 1, another member can still request the later seasons. When every season is already covered, the cog says there's nothing left to request.

Only the person who ran the command can use the menu. The cog submits requests using the configured instance API key, not as the Discord user. Overseerr handles the request as the instance administrator and can approve it immediately. The Discord approval role does not put new requests in a queue. The cog's success message confirms submission, not whether the request is pending or already approved.

### Approving Requests

Members with the approval role (see `setadminrole`) can use the command below to manually approve a pending request. It only works in a server, not in DMs, because it checks your roles.

```
[p]approve request_id
```
or
```
/approve request_id
```

## Features

- **Interactive Media Selection**: Users get a dropdown menu of search results with detailed information
- **Smart Status Checking**: Automatically checks if media is already available or requested
- **Detailed Results**: Shows media type, release date, and availability status for each result
- **Manual Approval Command**: A configured Discord role can approve pending requests
- **Full API Integration**: Direct integration with Overseerr's API for real-time status updates
- **Hybrid Commands**: Supports both traditional prefix commands and Discord slash commands
- **Error Handling**: Comprehensive error messages and user feedback
- **Permission Management**: Role-based access control for admin functions

## Commands

All commands support both prefix and slash command syntax:

### Admin Commands
These need Red's admin role, or the server owner or bot owner.

- **`[p]seturl <url>`** or **`/seturl <url>`**
  - Set the Overseerr URL for API communication
  - Example: `[p]seturl https://your-overseerr-url` or `/seturl https://your-overseerr-url`

- **`[p]setapikey <apikey>`** or **`/setapikey <apikey>`**
  - Set the Overseerr API Key (found in your Overseerr settings)
  - Example: `[p]setapikey 4OK6WLU8Fv2T...` or `/setapikey 4OK6WLU8Fv2T...`

- **`[p]setadminrole <role_name>`** or **`/setadminrole <role_name>`**
  - Set the name of the role that can use the manual approval command. Default `Overseerr Admin`. The role is matched by name in whichever server `approve` is used
  - Example: `[p]setadminrole Overseerr Admin` or `/setadminrole Overseerr Admin`

### User Commands
- **`[p]request <media name>`** or **`/request <media name>`**
  - Search for and request movies or TV shows
  - Displays an interactive select menu with detailed media information
  - Automatically checks availability status
  - Example: `[p]request The Matrix` or `/request The Matrix`

- **`[p]approve <request_id>`** or **`/approve <request_id>`**
  - Manually approve a pending media request (requires the role set with `setadminrole`, server only)
  - Example: `[p]approve 123` or `/approve 123`

## Support

If you encounter any issues or have questions, please open an issue on the [GitHub repository](https://github.com/pacnpal/Pac-cogs).
