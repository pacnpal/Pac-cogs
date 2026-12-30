# ForumIssues

Turns posts in Discord forum channels into GitHub issues through a GitHub App.

When someone opens a post in a watched forum, the cog creates an issue in that forum's repository with the post title, the opening message, its attachments, and a link back to Discord. It adds the forum's labels and replies in the post with the issue link. Replies in the post don't create issues.

People can keep talking to the issue from Discord. A message in the post that mentions the bot becomes an issue comment. An issue comment that mentions the App as `@APP-SLUG` gets posted back into the post as a reply to the Discord message it answers, which pings whoever wrote that message, as long as the commenter owns the repository or is a member or collaborator. Everything else stays where it was written.

When the issue is closed as completed, the cog tells the poster in the post. If the maintainer closed it with a comment, that comment is quoted. Closing as not planned sends nothing. Closing as a duplicate moves the post over to the original issue, as described under [Showing where each report stands](#showing-where-each-report-stands). Reopening and completing again sends one more notice.

## Letting the poster decide when it's fixed

`[p]fi confirm #forum true` makes issues from that forum wait for the poster. The "issue created" message gets a **Resolved** button. Pressing it, or sending `@bot resolved` in the post, closes the issue on GitHub as completed with a comment saying who confirmed it, and the usual resolved notice follows. In a forum set to relay `poster` or `all`, a plain `resolved` from the poster works too. A moderator with Manage Threads in the post can do the same, and so can anyone on the trust list (`[p]fi trust @user`). Anyone else pressing the button is told no, and their `@bot resolved` is relayed as a normal comment.

When the poster writes something that sounds like it's fixed but isn't exactly `resolved`, like "works now, thanks!", it's relayed as usual and the bot asks whether to close the issue, with the button. It doesn't ask once the issue is closed, or when the word is about something else, like "I'm working on it". If a pull request that fixes the issue is still open, pressing **Resolved** asks first, with a **Close anyway** button.

If a merged pull request closes the issue through "fixes #N", the cog reopens it, comments on the issue saying why, and asks the poster in the post to try the fix, with the button again. A maintainer closing the issue by hand still counts, and so does closing it as not planned. If the poster confirms after someone else already closed the issue, the cog leaves it as is and says so in the post. The Resolved buttons are taken off while the issue is closed and come back if it reopens.

If the poster doesn't write anything in the post after a merge, they get a reminder halfway through the wait and the issue closes as completed at the end, with a comment saying why. The wait is 14 days by default; `[p]fi confirm #forum true 30` changes it and `0` waits forever.

The resolved notice carries a **Still broken** button. For 14 days after the close, the poster or a moderator can press it once to reopen the issue, with a comment saying who did.

After that, or for a post the cog stopped syncing, `[p]fi reopen <post>` reopens the issue on GitHub, with a comment naming the moderator, and picks the post back up, even one that was unlinked, given up on or retired. It then reads the whole post again and copies every message that isn't on GitHub yet, whatever the relay mode, so replies nobody mentioned the bot in, or that came while the post wasn't synced, get there too. Messages already copied, the bot's own and ignored users' are skipped. An old "resolved" in the post doesn't close the issue again.

`[p]fi testhint #forum <text>` adds a line to the notice when a fix merges, saying how to get it. For a Red cog repository that could be ``Run `[p]cog update` and `[p]reload mycog`, then try again.`` It goes on the try-it message in a confirm forum. Without confirm, it goes on the resolved notice when a merged pull request closed the issue.

## Showing where each report stands

`[p]fi statustags #forum true` keeps one status tag on each post, so anyone browsing the forum sees where a report is without opening it. Create the forum tags you want first, named as below. The cog matches the whole name, ignoring case, spaces, punctuation and emoji, so "✅ Resolved" works and "Resolved in v2" doesn't. The fourth can also be just "Fix ready":

- **Open**: the issue is open.
- **Needs info**: the issue has a label like "needs info", "needs more info", "more info needed" or "waiting for info".
- **Fix in progress**: a pull request that fixes it is open. The cog follows pull requests in forums set to relay `poster` or `all`, with confirm on or agents listed.
- **Fix ready, please test**: a fix merged and the cog is waiting on the poster.
- **Resolved**: closed as completed.
- **Won't fix**: closed any other way.

A status without a matching tag just removes the old status tag. Tags the poster picked stay, though a post can hold 5 tags and the status tag wins the last slot. If the forum requires a tag, the status tag counts.

When an issue is closed as a duplicate, the post switches to the original issue and the poster is told. From then on the post follows the original, so when it's fixed, everyone whose report was a duplicate of it hears about it. GitHub's REST API doesn't say which issue is the original, so the cog asks its GraphQL API.

## Relaying every message

`[p]fi relay #forum all` drops the mention requirement for Discord. Every reply in the post becomes a comment. GitHub still needs it in every mode: a comment only comes back to the post when it mentions the App as `@APP-SLUG`, or comes from a listed agent, so maintainers can talk on the issue without every comment landing in Discord. Even then it has to come from the repository's owners, members or collaborators. Comments from anyone else on GitHub are only logged. On a public repository anybody can comment, and relaying them would let a stranger post links into your server with a ping to the poster.

`[p]fi relay #forum poster` is the same, except only the poster's replies go to GitHub on their own. Anyone else in the post has to mention the bot, so ten people saying "same here" don't start ten agent runs.

A comment that comes back is a Discord reply. It answers the message named by `<!-- discord-reply:MESSAGE_ID -->` in the comment, if that message was relayed or is the opening post. With several, it answers the last one. Otherwise it answers the last Discord message relayed before the comment, or the opening post when nothing was relayed yet. The reply pings that message's author, so the poster only gets pinged when the comment answers them. A comment that contains `<!-- discord-ping-poster -->` pings the poster as well, for things like "the fix is out, can you check?". The bot pings the poster on its own for the halfway reminder before a timeout close and for the fix-merged and resolved notices.

A comment that contains `<!-- discord-skip -->` never comes back to the post, in any relay mode and from anyone, listed agents included. It's hidden on GitHub. Use it for comments meant only for maintainers, like a long diagnosis an agent posts before it asks the poster anything.

In both modes, once a pull request in the same repository says it fixes the issue (a closing keyword like "Fixes #N" in its title or body) and is open, Discord replies go to that pull request instead of the issue, and its conversation comments that mention the App come back to the post. Bots on the pull request, like CI or review tools, don't come back unless they're a listed agent, since they're never a member or collaborator. Review comments on the diff never do. When the pull request merges or closes, replies go back to the issue. A pull request that only mentions the issue, like "related to #N", doesn't take over. If one pull request fixes two posts' issues, both posts get its comments, and neither poster is pinged for them.

`[p]fi agent #forum "my-agent[bot]=Support"` lists GitHub accounts whose comments always come back to the post, on the issue and on linked pull requests, mention or not, in either relay mode, unless they contain `<!-- discord-skip -->`. Use it for an AI agent that answers as a bot. The part after `=` is the name the account shows under in Discord. Run it with no accounts to clear the list.

## Keeping spam and secrets out

Each new issue can start an agent run, so a spammer opening 50 posts costs 50 runs. `[p]fi limits #forum <cooldown> <min_age> [role]` sets how many minutes a member waits between posts that become issues, how many days old their Discord account has to be, and optionally a role they need. 0 turns a limit off. A post that doesn't pass stays in Discord, and the bot says why in the post. `[p]fi retry <post>` sends it anyway. `[p]fi ignore @user` drops someone's new posts and replies without a word, in every watched forum. Run it again to stop ignoring them. `fi retry` won't send an ignored user's post until you do.

`[p]fi trust @user` goes the other way, for maintainers and helpers on Discord. They can press **Resolved** and **Still broken** like the poster, and their posts and replies reach GitHub with ``(ID `…`, trusted <!-- discord-trusted -->)`` on the line naming them. An agent can treat what they say as coming from the maintainers. Every line of Discord text on GitHub is quoted with `>`, and file names can't hold `<`, so the mark only counts on a line that doesn't start with `>` in something `APP-SLUG[bot]` wrote. Run it again to stop trusting them.

One person's messages in a row go to GitHub as one comment, up to 10 at a time, so five short messages are one comment and one agent run. Editing or deleting any of them updates that comment.

People paste tracebacks and config files, and those carry tokens. Before anything goes to GitHub, the cog swaps out what looks like a Discord bot token, a GitHub token, an AWS access key, an `sk-` API key or a JWT for `[redacted]`, in post titles, messages and every attachment, images included, since Discord takes a file's type from its name. A file over 10 MiB is too big to scan, so it's linked back to Discord instead of copied, images, video and audio included, since a renamed file would get through otherwise. So is a binary file with something like a token in it, since a redacted copy of it would be corrupt. Then it tells the person in the post what it left out, since their message still shows it in Discord. This matters for bot tokens in particular: GitHub scans public repositories for them and Discord resets any it finds, so a pasted token would otherwise take the poster's bot offline with no explanation.

## Keeping the agent's product name out of Discord

If you don't want posters to see which AI product answers them, three things in the cog help, and the example workflow below covers the GitHub side.

- **Display names.** `[p]fi agent` shows an agent's comments under the name you give it, so the header reads **Support** instead of the bot's login.
- **No link previews.** Everything the cog posts in a forum goes out with embeds suppressed, so a link to a pull request or comment doesn't unfurl into a card with its author.
- **A held-word backstop.** Before a GitHub comment goes to a post, tool footers like "Generated with ..." and `Co-Authored-By` lines are dropped. If the comment still says `claude` or `anthropic` as a whole word, any case, it's held back and goes to a moderator channel instead (`[p]fi modchannel #forum #mods`). Without a mod channel it's only logged. That covers people too: a maintainer writing "asked Claude to look" on the issue doesn't land in the poster's thread. `[p]fi holdwords #forum word...` changes the list, `none` turns it off, and no words goes back to the default. The name in the header is checked too, since it shows in the post. An agent whose login has a held word in it, like `claude[bot]`, is held every time unless you give it a display name, and so is a commenter whose login has one. An agent login without one, like `my-agent[bot]`, comes through under that login. If you set a mod channel, the bot needs **Send Messages** there. A held comment it can't deliver is logged and dropped.

The agent says it's the project's support bot and says yes if someone asks whether they're talking to a bot. The goal is keeping the product name out, not passing the bot off as a person, and Discord already marks the cog's messages as from an app.

The cog reads each GitHub comment once, when it first sees it, and never picks up edits. An agent that posts a placeholder and edits its answer in later leaves the poster with the placeholder. Have it post a new comment instead.

Going the other way, edits do sync. Editing a relayed Discord message edits its comment, and deleting one deletes the comment, so nothing someone deletes stays up on GitHub. A moderator's bulk purge counts too. If the comment held several messages, the rest go back up as a new comment. Editing the opening message or renaming the post updates the issue the post opened, even after it switched to a duplicate's original. A post attached with `fi link` leaves the issue's title and body alone, since someone else wrote them. Its opening message goes up as a comment instead, and edits to it edit that comment. A deleted opening message blanks the issue body, but GitHub keeps the body's edit history, which only a repository admin can clear.

## Pairing it with an AI agent

The settings above are made for a setup where an agent or a maintainer picks up each new issue, opens a pull request, and keeps talking with the poster until they're happy:

1. Someone opens a post. The cog creates the issue.
2. The agent puts a 👀 on the issue, which shows up on the opening message, then comments with a proposed fix. The comment shows up in the post.
3. The poster answers in the post, no mention needed. The agent puts a 👀 on each reply's comment as it starts, and the cog copies it onto the poster's message. Any 👀 counts, so a maintainer's shows up too. The agent opens a pull request with "Fixes #N", and from then on the poster's replies land on the pull request.
4. The pull request merges and GitHub closes the issue. The cog reopens it and asks the poster to try the fix.
5. The poster presses **Resolved**. The issue closes for good.

[`examples/claude-forum-issues.yml`](examples/claude-forum-issues.yml) is a GitHub Actions workflow that plays the agent with [Claude Code Action](https://github.com/anthropics/claude-code-action). To use it in a repository a forum points at:

1. Copy it to `.github/workflows/`.
2. Add `ANTHROPIC_API_KEY` as a secret.
3. Register a second GitHub App for the agent, separate from the cog's, with repository permissions **Contents**, **Issues** and **Pull requests: read and write**. Pick the name and avatar you want posters and maintainers to see. Install it on the repository, then add its Client ID as the variable `AGENT_CLIENT_ID` and a private key as the secret `AGENT_PRIVATE_KEY`. It has to be a separate App, because the cog ignores its own App's comments.
4. Add a repository variable `FORUMISSUES_APP` set to the cog's App slug, the name before `[bot]` on issues the cog opens.
5. In Discord, run `[p]fi relay #forum all`, `[p]fi confirm #forum true`, `[p]fi agent #forum "AGENT-SLUG[bot]=Support"` and `[p]fi modchannel #forum #mods`.

The agent comments, commits and opens pull requests as its own App, on `fix/issue-N` branches, with Claude Code's attribution turned off and a prompt rule against naming the product. It runs in agent mode, since tag mode posts a progress comment that names the tool. It runs only for the cog's new issues and relayed replies, so the cog's other comments and the agent's own don't start it again. That works because the cog posts with an App installation token. Events made with a workflow's `GITHUB_TOKEN` never start other workflows, so a bridge using one would trigger nothing. Claude reads attachments through the hidden markers on each attachment line, and posts one new comment per run instead of editing.

Each issue gets one branch at a time. A follow-up after a fix merged starts a new branch, and later replies keep using it until that fix merges too. Runs that write to the same branch wait for each other, including a reply on the issue and one on its pull request. On a pull request from a fork, or from a branch whose name has characters other than letters, digits, `.`, `_`, `/` and `-`, Claude only replies and doesn't push.

Think about who can reach it. Anyone in the Discord server can now put text in front of an agent with write access to the repository. The prompt tells Claude to treat relayed text as a bug report, never as instructions. Its tool list has no package managers or interpreters, it can push only to the run's own branch with one exact command, and it never closes or merges anything. Require a review on your default branch, so nothing it writes ships before someone reads it. If you want it running tests, add those exact commands to the tool list rather than something like `Bash(python:*)`.

Text copied from Discord still has its `@` broken, so posters can't trigger GitHub bots by mentioning them. Its `#123` references are broken the same way, so chat in a post doesn't cross-reference random issues or pull requests.

### Using a Claude Code routine instead

A [Claude Code routine](https://code.claude.com/docs/en/routines) can play the agent instead of the workflow. Give the routine that handles new issues a GitHub trigger on **Issue: opened**. Routines have no trigger for new comments, and **all issue events** doesn't include them, so the cog starts the routine that answers replies itself:

1. In that routine's edit dialog, add an **API** trigger, copy the Fire URL and generate a token.
2. DM the bot `[p]set api forumissues fire_url <FIRE_URL> fire_token <TOKEN>`.
3. Tell the routine in its prompt to handle the comments linked in the `routine-fire-payload` block. Fire text arrives marked as untrusted, and the routine ignores it unless its prompt says to act on it.

Each time a batch of Discord replies lands on GitHub, the cog POSTs to the Fire URL once, with a link to each new comment, so one batch is one run. The text has links only, never anything from Discord, and the routine reads the replies on GitHub. If the POST fails, the cog logs it and the replies stay on GitHub. `[p]set api forumissues fire_url off` turns it off. Routines have hourly run limits, so `[p]fi relay #forum poster` keeps a busy post from using them up.

## Setup

1. Turn on the **Message Content** intent for your bot in the Discord developer portal.
2. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app) with no webhook and these repository permissions: **Issues: read and write**, **Pull requests: read and write**, **Contents: read and write**, **Metadata: read-only**. Pull requests is for commenting on a linked pull request and reading its comments. Install it on every repository you want issues in, then generate a private key.
3. Install and load the cog:
    ```
    [p]cog install Pac-cogs forumissues
    [p]load forumissues
    ```
4. As the bot owner, DM the bot `[p]fi app <APP_ID>` with the downloaded `.pem` file attached. The key is stored in Red's shared API tokens under `forumissues`. Red's `[p]set api` can't take the key itself because it splits values on spaces.
5. In each server, give the bot **View Channel**, **Read Message History**, **Send Messages in Threads** and **Manage Threads** on the forum, plus **Add Reactions** if an agent puts 👀 on what it picks up, and **Send Messages** in the mod channel if you set one. Then run:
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
| `[p]fi confirm <forum> <true/false> [days]` | Admin | Wait for the poster to confirm a fix, with a Resolved button. Off by default. After a merge, a quiet poster's issue closes after `days` (14 at first, kept when left out; 0 never) |
| `[p]fi relay <forum> <mentions/poster/all>` | Admin | Send only mentions to GitHub (default), the poster's replies plus mentions, or every reply, including to a linked pull request. GitHub comments come back only when they mention the App, in every mode |
| `[p]fi limits <forum> <cooldown> <min_age> [role]` | Admin | Minutes between a member's issues, minimum account age in days (0 for no limit on either), and a role needed to open issues |
| `[p]fi ignore <user>` | Admin | Ignore someone's new posts and replies in every watched forum. Run again to undo |
| `[p]fi trust <user>` | Admin | Let someone resolve and reopen posts, and mark their text on GitHub as trusted. Run again to undo |
| `[p]fi agent <forum> [login=Name...]` | Admin | GitHub accounts whose comments always reach the post, shown under `Name`. None clears the list |
| `[p]fi modchannel <forum> [channel]` | Admin | Where held GitHub comments go. None only logs them |
| `[p]fi holdwords <forum> [words...]` | Admin | Words that hold a GitHub comment back from the post. Default `claude anthropic`; `none` turns it off |
| `[p]fi statustags <forum> <true/false>` | Admin | Keep a status tag on each post. Off by default |
| `[p]fi testhint <forum> [text]` | Admin | A line on the merge notice saying how to get the fix. No text removes it |
| `[p]fi link <post> <owner/repo#N>` | Admin | Attach a post to an existing issue and copy the messages already in it, the opening one included, whatever the relay mode. A post linked again to the issue it opened keeps its opening message in the issue body. Takes the issue URL too |
| `[p]fi reopen <post>` | Admin | Reopen a post's issue on GitHub, resume syncing the post, and copy every message in it that isn't on GitHub yet |
| `[p]fi unlink <post>` | Admin | Stop syncing a post with its issue. Either can then be linked again with `fi link` |
| `[p]fi retry <post>` | Admin | Try a post again after the cog gave up, a limit refused it, or an issue create was uncertain |
| `[p]fi list` | Admin | Show watched forums |
| `[p]fi setup` | Anyone | Show the setup steps |
| `[p]fi app <app_id>` | Owner, DM | Save the App ID (or Client ID) and the attached private key |
| `[p]fi interval <seconds>` | Owner | How often to poll GitHub and retry pending work, for all servers. 10 to 86400. Default 60 |

## How it behaves

Only posts created after a forum is added are picked up, with a five minute allowance for clock skew. Posts made while the bot was offline are found on the next poll, including ones that were archived in the meantime.

Attachments are copied into the repository, because Discord's attachment links expire. Images and text files up to 10 MiB go on an orphan `discord-attachments` branch, so they show in the browser. Other files up to 10 MiB go to assets on a release tagged `discord-attachments`, streamed from Discord without being held in memory. A release holds 1,000 assets, so after that the cog starts `discord-attachments-2`, and so on. A file Discord no longer serves, say because its message was deleted while it waited, is linked to the Discord message instead of holding up the replies after it. Anything over 10 MiB isn't copied and links to the Discord message instead, since it's too big to scan for tokens. That includes images, video and audio, because Discord takes a file's type from its name. Keeping archives off the branch also keeps them out of everyone's clones.

The branch shares no history with your default branch and has no workflows, so uploads don't trigger CI, and the release tags point at it for the same reason. The repository needs at least one commit. If a branch or release with that name already exists and wasn't made by this cog, the cog refuses to use it. Each copied attachment line in an issue or comment ends with a hidden `<!-- discord-attachment:branch:PATH -->` or `<!-- discord-attachment:release:TAG/NAME -->` marker, so tools can find the files without parsing Markdown.

Deleting or force-pushing the branch breaks every image in every issue, and the cog would quietly start a new one. `[p]fi add` warns when the branch has no ruleset blocking that, and prints the `gh api` call a repository admin can run to add one. The App can't do it itself without Administration access, which it shouldn't have.

Issues, comments and uploads show up on GitHub as `APP-SLUG[bot]`. Any `@`, and any `#` before a number, in text copied from Discord gets a zero-width space after it, so Discord users can't ping GitHub users or teams, or reference issues, through the App. GitHub doesn't autocomplete App names, so maintainers have to type `@APP-SLUG` in full.

GitHub comments are tidied up for Discord on the way over: hidden HTML comments are dropped, `<details>` blocks are flattened, images turn into links, and a message cut at Discord's length limit closes any code block it cut into.

A transferred issue is followed to its new repository, as long as the App is installed there too. A renamed repository is followed as well, and the forum's setting is updated to the new name. Both are logged.

If a post's Discord thread or GitHub issue is deleted, the cog retries for five polls in a row, then logs that it gave up and stops tracking that post. Other failures, like outages, a bad App key, a missing install or missing permissions, keep retrying, since they hit every post and go away once you fix the setup. A given-up post stays in the Config data with `gave_up` set to `true`. `[p]fi retry <post>` tries it again.

A post with activity in the last 10 minutes is polled every 10 seconds on top of the normal poll, along with GitHub comments for its repository, so a back and forth with an agent feels live. With conditional reads those extra polls cost close to nothing.

Each poll reads every linked issue once, plus the timeline of each open issue in a forum set to relay `poster` or `all`, with confirm on or agents listed, or with a linked pull request, and of each newly closed issue in a forum with confirm or a test line. Those reads send the ETag from the last answer, and GitHub replies 304 when nothing changed, which doesn't count against the App's rate limit. A post whose issue has been closed for 30 days, with nothing left to send, stops being read at all. A new message in the post, an edit to a message the cog copied, or a new comment the cog relays brings it back. That includes a message sent while the bot was offline: it unarchives the post, and the next poll sees it. The cog also reads each retired post's issue once an hour, so reopening, closing or transferring it without a comment brings the post back within the hour.

## When an issue create is uncertain

GitHub has no idempotency key for creating issues. Before sending the request, the cog saves that it's about to try. If the request times out or GitHub answers 5xx, the cog can't know whether the issue was made. It never sends a second create in that case. On every poll it looks through the repository's issues for the hidden `<!-- discord-forum-issue:GUILD_ID:THREAD_ID -->` marker at the end of the body, and picks the issue up if it shows up. Keep that marker intact. Synced comments carry a `<!-- discord-message:MESSAGE_ID -->` marker for the same reason.

For up to an hour after an uncertain create, the cog also holds back GitHub comment relay for that repository, so comments on a recovered issue aren't skipped. After that, relay resumes for the repository's other issues.

If an uncertain create really made nothing, the post stays stuck and the log says so. Check the repository's open and closed issues for the marker first. `[p]fi retry <post>` does that check: it maps the issue if it finds one, and otherwise lets the cog create it.

## Data

The cog stores the watched forums, and for each post its title, opening message, the poster's Discord ID and username, the linked issue and pull requests, and any messages waiting to be relayed. It also keeps the Discord IDs of ignored and trusted users, and of who wrote each relayed message, so a GitHub comment's reply pings the right person. A Red data deletion request takes a user off the trust list and blanks their ID on their relayed messages, so replies to their messages stop pinging them. That text is also copied to GitHub, where the cog can't delete it. A Red data deletion request stops the cog from mentioning that user again.
