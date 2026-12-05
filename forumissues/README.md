# ForumIssues

Turns posts in Discord forum channels into GitHub issues through a GitHub App.

When someone opens a post in a watched forum, the cog creates an issue in that forum's repository with the post title, the opening message, its attachments, and a link back to Discord. It adds the forum's labels and replies in the post with the issue link. Replies in the post don't create issues.

People can keep talking to the issue from Discord. A message in the post that mentions the bot becomes an issue comment. An issue comment that mentions the App as `@APP-SLUG` gets posted back into the post and pings the person who opened it. Everything else stays where it was written.

When the issue is closed as completed, the cog tells the poster in the post. If the maintainer closed it with a comment, that comment is quoted. Closing as not planned or duplicate sends nothing. Reopening and completing again sends one more notice.

## Letting the poster decide when it's fixed

`[p]fi confirm #forum true` makes issues from that forum wait for the poster. The "issue created" message gets a **Resolved** button. Pressing it, or sending `@bot resolved` in the post, closes the issue on GitHub as completed with a comment saying who confirmed it, and the usual resolved notice follows. A moderator with Manage Threads in the post can do the same. Anyone else pressing the button is told no, and their `@bot resolved` is relayed as a normal comment.

If a merged pull request closes the issue through "fixes #N", the cog reopens it, comments on the issue saying why, and asks the poster in the post to try the fix, with the button again. A maintainer closing the issue by hand still counts, and so does closing it as not planned. If the poster confirms after someone else already closed the issue, the cog leaves it as is and says so in the post.

## Relaying every message

`[p]fi relay #forum all` drops the mention requirement in both directions. Every reply in the post becomes a comment, and every comment on the issue comes back to the post, except the App's own.

Once a pull request in the same repository references the issue and is open, Discord replies go to that pull request instead of the issue, and its conversation comments come back to the post. Bots on the pull request, like CI or review tools, only come back if they mention the App. Review comments on the diff never do. When the pull request merges or closes, replies go back to the issue.

The two settings are made for a setup where an AI agent or a maintainer picks up each new issue, opens a pull request, and keeps talking with the poster there until they're happy:

1. Someone opens a post. The cog creates the issue.
2. The agent comments on the issue with a proposed fix. The comment shows up in the post.
3. The agent opens a pull request with "Fixes #N". From then on the poster's replies land on the pull request, where the agent is watching.
4. The pull request merges and GitHub closes the issue. The cog reopens it and asks the poster to try the fix.
5. The poster presses **Resolved**. The issue closes for good.

Text copied from Discord still has its `@` broken, so posters can't trigger GitHub bots by mentioning them. Pick up new issues and pull request comments from the agent's side instead.

## Setup

1. Turn on the **Message Content** intent for your bot in the Discord developer portal.
2. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app) with no webhook and these repository permissions: **Issues: read and write**, **Contents: read and write**, **Metadata: read-only**. Install it on every repository you want issues in, then generate a private key.
3. Install and load the cog:
    ```
    [p]cog install Pac-cogs forumissues
    [p]load forumissues
    ```
4. As the bot owner, DM the bot `[p]fi app <APP_ID>` with the downloaded `.pem` file attached. The key is stored in Red's shared API tokens under `forumissues`. Red's `[p]set api` can't take the key itself because it splits values on spaces.
5. In each server, give the bot **View Channel**, **Read Message History**, **Send Messages in Threads** and **Manage Threads** on the forum, then run:
    ```
    [p]fi add #bug-reports owner/repo bug "needs triage"
    ```
    Every label has to exist in the repository already. The command checks that, plus the App's access and the bot's permissions, before it saves anything.

For GitHub Enterprise, also run `[p]set api forumissues api_base https://github.example.com/api/v3`.

## Commands

`[p]fi` is short for `[p]forumissues`. These are prefix commands only; there are no slash commands. Admin means a Red admin role or the Manage Server permission.

| Command | Who | What |
| --- | --- | --- |
| `[p]fi add <forum> <owner/repo> [labels...]` | Admin | Watch a forum, or change its repository or labels |
| `[p]fi remove <forum>` | Admin | Stop watching a forum. Existing issue links are kept. Takes a channel ID too, for a forum that was deleted |
| `[p]fi confirm <forum> <true/false>` | Admin | Wait for the poster to confirm a fix, with a Resolved button. Off by default |
| `[p]fi relay <forum> <mentions/all>` | Admin | Relay only mentions (default), or every message, including on a linked pull request |
| `[p]fi list` | Admin | Show watched forums |
| `[p]fi setup` | Anyone | Show the setup steps |
| `[p]fi app <app_id>` | Owner, DM | Save the App ID (or Client ID) and the attached private key |
| `[p]fi interval <seconds>` | Owner | How often to poll GitHub and retry pending work, for all servers. 10 to 86400. Default 60 |

## How it behaves

Only posts created after a forum is added are picked up, with a five minute allowance for clock skew. Posts made while the bot was offline are found on the next poll, including ones that were archived in the meantime.

Attachments are copied into the repository on an orphan `discord-attachments` branch, because Discord's attachment links expire. The branch shares no history with your default branch and has no workflows, so uploads don't trigger CI. The repository needs at least one commit. If a branch with that name already exists and wasn't made by this cog, the cog refuses to use it. Files over 10 MiB aren't copied and link to the Discord message instead.

Issues, comments and uploads show up on GitHub as `APP-SLUG[bot]`. Any `@` in text copied from Discord gets a zero-width space after it, so Discord users can't ping GitHub users or teams through the App. GitHub doesn't autocomplete App names, so maintainers have to type `@APP-SLUG` in full.

If a post's Discord thread or GitHub issue is deleted, the cog retries for five polls in a row, then logs that it gave up and stops tracking that post. Other failures, like outages, a bad App key, a missing install or missing permissions, keep retrying, since they hit every post and go away once you fix the setup. A given-up post stays in the Config data with `gave_up` set to `true`. To retry it, stop the bot, remove that field, and start it again.

Each poll reads every linked issue once, plus the timeline of each open issue in a forum that relays everything. That's fine for a community server. If you have thousands of open posts, raise the interval.

## When an issue create is uncertain

GitHub has no idempotency key for creating issues. Before sending the request, the cog saves that it's about to try. If the request times out or GitHub answers 5xx, the cog can't know whether the issue was made. It never sends a second create in that case. On every poll it looks through the repository's issues for the hidden `<!-- discord-forum-issue:GUILD_ID:THREAD_ID -->` marker at the end of the body, and picks the issue up if it shows up. Keep that marker intact. Synced comments carry a `<!-- discord-message:MESSAGE_ID -->` marker for the same reason.

For up to an hour after an uncertain create, the cog also holds back GitHub comment relay for that repository, so comments on a recovered issue aren't skipped. After that, relay resumes for the repository's other issues.

If an uncertain create really made nothing, the post stays stuck and the log says so. Check the repository's open and closed issues for the marker first. If there's truly no issue, stop the bot, set that post's `attempted` to `false` in the cog's Config data (`cogs/ForumIssues/settings.json` under Red's data path with the JSON backend), and start it again.

## Data

The cog stores the watched forums, and for each post its title, opening message, the poster's Discord ID and username, the linked issue and pull requests, and any messages waiting to be relayed. That text is also copied to GitHub, where the cog can't delete it. A Red data deletion request stops the cog from mentioning that user again.
