"""
Single source of truth for every bot command.

Read by:
  - runner.register_commands()  → drives the Telegram BotCommand menu
                                  (default scope = user commands;
                                  admin scope = user + admin commands).
  - handlers/core.help_commands() → renders /help, /help admin, and the
                                    per-command detail view /help <name>.

If you add, rename, or remove a command, edit ONLY this file. The
CLAUDE.md command-registry sync rule is satisfied automatically — both
the menu and /help re-render from this list.

Schema per entry:
  name      str           command keyword, no leading slash, lowercase, _ separator
  aliases   list[str]     short aliases (no slash); used for both /help lookup and
                          the user-facing "(also /alias)" hint
  scope     "user" | "admin" | "super_admin"
                          "user"        → everyone can run; appears in user menu + both /help views
                          "admin"       → chat-admin only; appears in admin menu + /help admin
                          "super_admin" → bot-owner only (config.ADMINS); not in any menu,
                                          shown in /help admin
  category  str           heading the command groups under in /help
  args      str           argument format hint, e.g. "[title]" or "name <in|out|maybe>"
  sample    str           one full example invocation, including any args
  summary   str           one-line description for the bot menu and the /help list
  details   str           multi-line explanation for /help <name>. Plain text;
                          escape Markdown specials yourself if you include them.
  menu      bool          OPTIONAL, default True. False = typed-only: left out of
                          the Telegram menu (capped at 100 entries) but still in
                          /help and still works when typed.
"""

COMMANDS = [
    # ───────────────────────────── USER ─────────────────────────────
    {
        "name": "in", "aliases": [], "scope": "user", "category": "Vote",
        "args": "[comment]", "sample": "/in running 5 mins late",
        "summary": "Mark yourself as attending",
        "details": (
            "Marks you as IN for the current rollcall. If a comment is given, "
            "it's shown next to your name in the IN list.\n\n"
            "If multiple rollcalls are active, append ::N to target a specific "
            "one (e.g. /in ::2).\n\n"
            "Someone on the list has your name? You are shown with your @username, "
            "e.g. Amit (amit_k). No username yet? Set one in Telegram (Settings → "
            "Username) and vote again, or ask an admin to /rename you."
        ),
    },
    {
        "name": "out", "aliases": [], "scope": "user", "category": "Vote",
        "args": "[comment]", "sample": "/out can't make it",
        "summary": "Mark yourself as not attending",
        "details": "Marks you as OUT. Optional comment shown in the OUT list. ::N targets one rollcall.",
    },
    {
        "name": "maybe", "aliases": [], "scope": "user", "category": "Vote",
        "args": "[comment]", "sample": "/maybe will know by 5pm",
        "summary": "Mark yourself as undecided",
        "details": "Marks you as MAYBE. Optional comment shown next to your name. ::N targets one rollcall.",
    },
    {
        "name": "rollcalls", "aliases": ["r"], "scope": "user", "category": "View Lists",
        "args": "", "sample": "/rollcalls",
        "summary": "List all active rollcalls",
        "details": "Lists every currently-open rollcall in this chat with their numbers (used for ::N targeting).",
    },
    {
        "name": "calendar", "aliases": ["cal", "when", "w"], "scope": "user", "category": "View Lists",
        "args": "", "sample": "/calendar",
        "summary": "See what's coming up",
        "details": (
            "One merged, chronological list of everything scheduled for this chat: "
            "active rollcalls (when they close), pending one-time scheduled rollcalls "
            "(when they start), and recurring templates (their next auto-start). "
            "Open rollcalls with no time set are listed too. Visible to everyone — "
            "for managing schedules, admins use /schedules. /when and /w still "
            "work and show this list."
        ),
    },
    {
        "name": "teams", "aliases": [], "scope": "user", "category": "View Lists",
        "args": "[::N] | on | off", "sample": "/teams ::2",
        "summary": "Make and view teams for the game",
        "details": (
            "Teams are OFF until an admin turns them on: /teams on, or /sport game | football | "
            "cricket (also 🎯 What the group does in the web page's group settings); /teams off "
            "or /sport event hides them again.\n\n"
            "Once on, /teams shows the team sheet for an open rollcall, with buttons - the "
            "same as the panel's Teams button and the Teams card on the web page. Pick 2-4 "
            "teams and the players IN right now (guests included) are split at random. "
            "Anyone can pick the number of teams, reshuffle, or use Swap players to trade "
            "two players (or just move one) until the teams are locked. Lock/unlock and "
            "Publish (post the teams to the "
            "group, with the game's date, time, place, IN count and fee) are admin-only, and teams lock on their own at game time.\n\n"
            "Teams follow the IN list, locked or not: someone who drops out is taken off "
            "without a reshuffle, and the next person IN - by vote, /sif or the waitlist, "
            "however much later - takes that empty spot on the same team. With no empty "
            "spot, a newcomer joins the smallest team. Waitlist and MAYBE are not on teams. "
            "When the game ends, the summary lists the teams in place of the IN list.\n\n"
            "Every Publish is saved as a version (v1, v2...), and a republish says what changed "
            "since the last one. Someone reshuffled by mistake? 🕘 Versions on the sheet (or the "
            "web page's Teams card) lists them, with what restoring each would change - anyone "
            "can restore one while the teams are unlocked. The newest 5 are kept, an admin can "
            "clear them, and they're deleted when the rollcall ends. Every team change, with who "
            "made it, is in the web page's Recent activity.\n\n"
            "Each rollcall has its own teams. ::N picks the rollcall (as in /rollcalls); "
            "without it, rollcall #1.\n\n"
            "Plays football or cricket? An admin sets /sport and the teams are shown on a pitch "
            "(football) or by role (cricket) - see /lineup. Just a gathering? /sport event "
            "turns teams off."
        ),
    },
    {
        "name": "lineup", "aliases": [], "scope": "user", "category": "View Lists",
        "args": "[pic] [::N]", "sample": "/lineup pic",
        "summary": "Show the teams by position (football, hockey, futsal, basketball) or role (cricket)",
        "details": (
            "For groups with a sport set (/sport) and 2, 3 or 4 teams. Football: who plays where "
            "(GK, DEF, MID, FWD) and the subs. Cricket: each player's role - 🧤 WK, 🏏 BAT, "
            "⭐ AR (all-rounder), 🎯 BOWL - set on the web page (no pitch or formation for "
            "cricket). /lineup pic sends a picture. Both show the game's date, time, place, "
            "IN count and fee under the title.\n\n"
            "Football details:\n"
            "Players per side starts at the IN list split by the number of teams (16 or 17 IN "
            "in 2 teams: 8-a-side; 20 IN in 3 teams: 6-a-side) and can be lowered for more subs. "
            "Each team picks its own formation (with 3 or 4 teams, each gets its own "
            "half-pitch); how the teams play is up to the admin. Drag players into "
            "positions on the group's web page (🏟 Arrange on web): drop one on another to swap. "
            "Teams are filled into positions when they're made; someone IN later is a sub, "
            "and someone who drops leaves an empty spot.\n\n"
            "Same lock as teams. When publishing, admins choose 📣 Post text (easy to copy "
            "into a forum) or 🖼 Post picture. On the web, 📋 Copy text copies it with the "
            "game details too."
        ),
    },
    {
        "name": "sport", "aliases": [], "scope": "admin", "category": "Settings",
        "args": "[event | game | football | hockey | futsal | basketball | cricket]", "sample": "/sport football",
        "summary": "Set what the group does: event, game or a sport",
        "details": (
            "event: a gathering - no teams, just who's coming. "
            "game: split the IN list into 2, 3 or 4 teams (numbered lists). "
            "football: each team's formation is shown on a pitch with positions (2, 3 or 4 "
            "teams), 4-11 a side. hockey: the same pitch, 6-11 a side. futsal: the same, 4-6 a side. "
            "basketball: five a side on a court - PG, SG, SF, PF and C. "
            "cricket: each player gets a role - wicket-keeper, batter, all-rounder, bowler - "
            "and a batting order (cricket doesn't need a formation view). Every sport can name a "
            "captain and vice-captain per team on the web page. See /teams and /lineup. "
            "/sport off drops the sport and keeps teams as they are. Alone, shows the current "
            "setting. Also in the web page's group settings (🎯 What the group does)."
        ),
        "menu": False,
    },
    {
        "name": "whos_in", "aliases": ["wi"], "scope": "user", "category": "View Lists",
        "args": "", "sample": "/wi",
        "summary": "Show who's IN",
        "details": "Prints the current IN list for the active rollcall. ::N for a specific one.",
    },
    {
        "name": "whos_out", "aliases": ["wo"], "scope": "user", "category": "View Lists",
        "args": "", "sample": "/wo",
        "summary": "Show who's OUT",
        "details": "Prints the OUT list. ::N for a specific rollcall.",
    },
    {
        "name": "whos_maybe", "aliases": ["wm"], "scope": "user", "category": "View Lists",
        "args": "", "sample": "/wm",
        "summary": "Show who's undecided",
        "details": "Prints the MAYBE list. ::N for a specific rollcall.",
    },
    {
        "name": "whos_waiting", "aliases": ["ww"], "scope": "user", "category": "View Lists",
        "args": "", "sample": "/ww",
        "summary": "Show the waitlist",
        "details": "Prints the waitlist (users who voted IN after the IN limit was reached).",
    },
    {
        "name": "weather", "aliases": [], "scope": "user", "category": "View Lists",
        "args": "[::N] | alerts [on|off]", "sample": "/weather",
        "summary": "Rain forecast for the game",
        "details": (
            "Forecast for the open game's time and /location, from several independent "
            "models (ECMWF, GFS, ICON, MET Norway): \"3 of 4 forecasts expect rain\".\n"
            "Needs a location and a game time (/set_rollcall_time). If the place isn't found, "
            "add the area or city, or paste coordinates like 12.97,77.59.\n"
            "/weather alerts on|off — (admins) post the forecast automatically the evening "
            "before and a few hours before each game, only if rain is expected. Information "
            "only — nothing is cancelled."
        ),
    },
    {
        "name": "recap", "aliases": [], "scope": "user", "category": "Stats & History",
        "args": "", "sample": "/recap",
        "summary": "Your games, streaks and teammates",
        "details": (
            "Your games played, streak, last 10 games, who you play with most and your dues "
            "balance. In a DM it covers each group you play in. Also on the web: Stats tab."
        ),
    },
    {
        "name": "stats", "aliases": ["s"], "scope": "user", "category": "Stats & History",
        "args": "[group | year [YYYY] | month [YYYY-MM] | days [N] | top | ghost | @user | name]",
        "sample": "/stats top",
        "summary": "Attendance stats and leaderboard",
        "details": (
            "/stats              — your own attendance, voting, streak\n"
            "/stats group        — chat-wide attendance summary (incl. proxies)\n"
            "/stats year [YYYY]  — the year in review (posted to the group on 1 Jan)\n"
            "/stats month [YYYY-MM] — a month in review (the 1st-of-month card, in words)\n"
            "/stats days [N]     — which game days fill up, per limit (all games, or last N days)\n"
            "/stats top          — top 10 by real attendance (incl. proxies)\n"
            "/stats ghost        — no-show leaderboard\n"
            "/stats @user        — another member's stats (use @username)\n"
            "/stats <Name>       — another member or proxy by display name\n"
            "/stats bot          — bot-wide stats (super-admin only)"
        ),
    },
    {
        "name": "history", "aliases": [], "scope": "user", "category": "Stats & History",
        "args": "[count] [page]", "sample": "/history 5 2",
        "summary": "Past ended rollcalls",
        "details": "Lists previously-ended rollcalls with IN counts. Default 10 per page.",
    },
    {
        "name": "summary", "aliases": [], "scope": "user", "category": "Stats & History",
        "args": "[days]", "sample": "/summary 14",
        "summary": "Recap of recent sessions",
        "details": (
            "Shows a recap of the last 7 days (or a custom period up to 90 days): "
            "number of sessions, average attendance, top 3 attendees, and a per-session list."
        ),
    },
    {
        "name": "export_stats", "aliases": ["es"], "scope": "user", "category": "Stats & History",
        "args": "", "sample": "/export_stats",
        "summary": "Export the leaderboard as a CSV file",
        "details": (
            "Sends a CSV file with one row per member (real or proxy): sessions "
            "attended, sessions voted, attendance/voting rate, ghost count, and "
            "current/best streak. Same shape as /dues_export, for attendance data "
            "instead of dues. Anyone in the group can export it."
        ),
    },
    {
        "name": "timezone", "aliases": ["tz"], "scope": "admin", "category": "Settings",
        "args": "[Region/City]", "sample": "/timezone Asia/Kolkata",
        "summary": "Set the group's timezone",
        "details": "Sets the bot's timezone for this chat — used for /calendar, scheduled templates, and auto-close timing. Changing it needs admin rights once the group has run /set_admins; anyone can run it with no argument to see the current timezone and get a one-tap browser-based detect link (Telegram itself has no way to know your group's location).",
    },
    {
        "name": "help", "aliases": [], "scope": "user", "category": "Settings",
        "args": "[command | admin]", "sample": "/help start_roll_call",
        "summary": "Help — /help <command> for command details",
        "details": (
            "/help          — list user commands\n"
            "/help admin    — list admin commands\n"
            "/help <name>   — detailed help for a single command (args, example, full description)"
        ),
    },
    {
        "name": "version", "aliases": ["v"], "scope": "user", "category": "Settings",
        "args": "", "sample": "/version",
        "summary": "Show bot version",
        "details": "Prints the deployed version of the bot and a short changelog summary.",
    },
    {
        "name": "app", "aliases": ["install"], "scope": "user", "category": "Settings",
        "args": "", "sample": "/app",
        "summary": "QR code to install the RollCall app on your phone",
        "details": (
            "Posts a QR code for this group's web page. Scan it with your phone's "
            "camera and the page opens with install steps for that phone — one tap "
            "on Android, Share → Add to Home Screen on iPhone. The installed app "
            "opens straight to your groups, full screen, and can send notifications.\n\n"
            "You can also install any time from the web page: account menu → 📲 Install app. "
            "Requires WEB_BASE_URL to be configured on the server."
        ),
    },
    {
        "name": "weblink", "aliases": [], "scope": "user", "category": "Settings",
        "args": "", "sample": "/weblink",
        "summary": "Get web voting links for this group",
        "details": (
            "Returns two types of links:\n\n"
            "📌 Permanent group link — bookmark this once. Always shows the current "
            "active rollcall(s) for this group. Works even when Telegram is down.\n\n"
            "🔗 Per-rollcall links — direct links for each active rollcall. "
            "Expire when the rollcall ends.\n\n"
            "Anyone with a link can vote via their browser — no Telegram account needed. "
            "People without Telegram can also sign in with their email on the page and join "
            "as themselves (their votes, stats and dues count like a member's, and they get "
            "notices by email or web push). Turn on Admin → Members & joining → 'Approve new "
            "members' to approve each one; admins can remove them there too.\n\n"
            "No Telegram group at all? Anyone can create a web-only group from the web page "
            "(＋ Create group).\n\n"
            "Requires WEB_BASE_URL to be configured on the server (and SMTP_* for email sign-in)."
        ),
    },
    {
        "name": "mytoken", "aliases": [], "scope": "user", "category": "Settings",
        "args": "[off]", "sample": "/mytoken",
        "summary": "Get your personal web login code (DM)",
        "details": (
            "DMs you a persistent personal login code for the web portal — enter it "
            "under “Login with code” to verify your identity without Telegram (works "
            "even when Telegram is down).\n\n"
            "One active code per account: running /mytoken again replaces the old "
            "code, /mytoken off revokes it. Keep the code private — anyone who has "
            "it can act as you on the web."
        ),
    },

    # ──────────────────────────── ADMIN ─────────────────────────────
    {
        "name": "weblogin", "aliases": [], "scope": "admin", "category": "Settings",
        "args": "<name or @username>",
        "sample": "/weblogin Amit",
        "summary": "Generate a one-time web login link for a member",
        "details": (
            "Creates a single-use login URL for a group member who cannot go through "
            "the normal Telegram verification flow — for example when Telegram is down "
            "or the member doesn't have the app installed.\n\n"
            "Only a real Telegram admin of the group can run it, and the link is sent "
            "to you in a private chat (start a DM with the bot first), never posted in "
            "the group.\n\n"
            "The link expires in 7 days and can only be used once. Share it via "
            "WhatsApp, SMS, or email. When the member opens it, they are automatically "
            "authenticated on the group web page.\n\n"
            "The member must have previously chatted in the group so the bot knows "
            "their account (run /weblink first to register yourself).\n\n"
            "Example: /weblogin @Amit_Shah or /weblogin Ravi"
        ),
    },
    {
        "name": "start_roll_call", "aliases": ["src"], "scope": "admin", "category": "Rollcall",
        "args": "[title] [repeat=daily|weekly|biweekly|monthly]", "sample": "/src Friday Football repeat=weekly",
        "summary": "Start a new rollcall",
        "details": (
            "Starts a rollcall in this chat. If title is omitted, defaults to 'Roll Call'. "
            "Sends the inline vote panel immediately so members can vote in one tap. "
            "Admin-only. If multiple rollcalls are active, each is numbered for ::N targeting.\n\n"
            "Add repeat=daily|weekly|biweekly|monthly to also make it auto-recur — this "
            "sets up a template scheduled for this same weekday/day-of-month and time, "
            "skipping /set_template + /schedule_template entirely. The template is named "
            "after the title; if one with that name already exists it is left untouched "
            "and the game won't repeat (use a different title, or /schedule_template). "
            "See /calendar for what's coming up, /schedules to manage or turn it off."
        ),
    },
    {
        "name": "repeat", "aliases": ["rpt"], "scope": "admin", "category": "Rollcall",
        "args": "[repeat=daily|weekly|biweekly|monthly]", "sample": "/repeat repeat=weekly",
        "summary": "Start a new rollcall cloned from the last one",
        "details": (
            "Clones the last ended rollcall's title, IN-list limit, location, and event fee "
            "into a fresh rollcall — no retyping the same settings every week. "
            "Finalize time is NOT carried over; set it with /srt if needed.\n\n"
            "Add repeat=daily|weekly|biweekly|monthly to also make it auto-recur from here on "
            "— see /src's repeat= for details."
        ),
    },
    {
        "name": "end_roll_call", "aliases": ["erc"], "scope": "admin", "category": "Rollcall",
        "args": "[played] [::N]", "sample": "/erc ::2",
        "summary": "End the active rollcall",
        "details": (
            "Closes the rollcall, prints the final IN/OUT/MAYBE lists, attributes the ender, and "
            "triggers the late / no-show review if ghost tracking is on.\n\n"
            "Before the game's set time, or when it has no time, the bot first asks whether the "
            "game happened: ✅ Played ends it as usual, 🚫 Cancelled cancels it like /xrc (no "
            "stats, pick a reason), ↩️ Keep it open does nothing. /erc played skips the question."
        ),
    },
    {
        "name": "cancel_roll_call", "aliases": ["xrc"], "scope": "admin", "category": "Rollcall",
        "args": "[reason] [::N]", "sample": "/xrc rain",
        "summary": "Cancel a rollcall — no stats recorded",
        "details": (
            "Cancels the rollcall without recording any attendance stats. "
            "Use this when the session didn't happen (bad weather, venue unavailable, too few players, etc.).\n\n"
            "Cancelled sessions:\n"
            "• Are stored in history as CANCELLED\n"
            "• Are excluded from attendance rate and total session counts\n"
            "• Do NOT break streaks — they are treated as if the session never happened\n"
            "• Do NOT trigger ghost tracking\n\n"
            "An optional reason can be added: /xrc rain    /xrc venue closed\n\n"
            "Also available as a 🗑 Cancel RollCall button on the panel and on "
            "the group web page — both ask for the reason too, but it's optional there.\n\n"
            "Use /erc to end a session normally (stats recorded)."
        ),
    },
    {
        "name": "panel", "aliases": [], "scope": "admin", "category": "Rollcall",
        "args": "[::N]", "sample": "/panel",
        "summary": "Resend vote panel with buttons",
        "details": "Re-sends the inline vote panel (useful if it scrolled out of view).",
    },
    {
        "name": "card", "aliases": ["mc"], "scope": "admin", "category": "Rollcall",
        "args": "[::N]", "sample": "/card",
        "summary": "Share match-day player card",
        "details": (
            "Generates a shareable image card showing the current IN list — "
            "great for posting to WhatsApp or other group chats.\n\n"
            "Use `::N` to pick from multiple active rollcalls."
        ),
    },
    {
        "name": "set_title", "aliases": ["st"], "scope": "admin", "category": "Settings",
        "args": "title", "sample": '/st "Sunday League W3"',
        "summary": "Set rollcall title",
        "details": "Renames the active rollcall. Shown in vote panels and history.",
    },
    {
        "name": "set_limit", "aliases": ["sl"], "scope": "admin", "category": "Settings",
        "args": "N", "sample": "/sl 14",
        "summary": "Set max IN attendees (0 = unlimited)",
        "details": "Caps the IN list. Extra IN votes go to the waitlist; they auto-promote when someone goes OUT.",
    },
    {
        "name": "set_rollcall_time", "aliases": ["srt"], "scope": "admin", "category": "Settings",
        "args": "DD-MM-YYYY HH:MM", "sample": "/srt 12-06-2026 19:30",
        "summary": "Set rollcall auto-close time",
        "details": "Schedules an auto-close at the given time. Triggers /erc behaviour automatically.",
    },
    {
        "name": "set_rollcall_reminder", "aliases": ["srr"], "scope": "admin", "category": "Settings",
        "args": "hours", "sample": "/srr 2",
        "summary": "Set reminder hours before close",
        "details": "Sends a one-time reminder ping N hours before the scheduled auto-close.",
    },
    {
        "name": "event_fee", "aliases": ["ef"], "scope": "admin", "category": "Settings",
        "args": "amount", "sample": "/ef 1200",
        "summary": "Set total event fee",
        "details": "Sets the total cost of the event. Shown in panels; used by /individual_fee.",
    },
    {
        "name": "individual_fee", "aliases": ["if"], "scope": "admin", "category": "Settings",
        "args": "", "sample": "/if",
        "summary": "Per-person fee split",
        "details": "Divides the configured event fee by the current IN-list size.",
    },
    {
        "name": "location", "aliases": ["loc"], "scope": "admin", "category": "Settings",
        "args": "[place] [::N]", "sample": "/loc Indiranagar Turf 3",
        "summary": "Set or show the event location",
        "details": (
            "With a place (admin): stores it, shown in panels and reminders. "
            "Alone (anyone): shows where the rollcall is, or says no location is set yet. "
            "::N picks the rollcall, as in /rollcalls."
        ),
    },
    {
        "name": "shh", "aliases": [], "scope": "admin", "category": "Settings",
        "args": "", "sample": "/shh",
        "summary": "Enable silent mode (no ack messages)",
        "details": "Suppresses per-vote acknowledgement messages. Panels still update silently.",
    },
    {
        "name": "louder", "aliases": [], "scope": "admin", "category": "Settings",
        "args": "", "sample": "/louder",
        "summary": "Disable silent mode",
        "details": ("Turns silent mode (/shh) off: each vote is acknowledged in the group again "
                    "(\"Asha is now IN!\"). For a summary every few hours instead, see /vote_digest."),
    },
    {
        "name": "vote_digest", "aliases": [], "scope": "admin", "category": "Settings",
        "args": "[hours | off]", "sample": "/vote_digest 6",
        "summary": "Bundle vote notices into one summary",
        "details": (
            "A middle setting between one message per vote and /shh.\n"
            "/vote_digest 6   — stay quiet, and every 6 hours post one summary of who\n"
            "                   moved (only if the list changed). 1-48 hours.\n"
            "/vote_digest off — back to one message per vote.\n"
            "/vote_digest     — show the current setting.\n"
            "/shh and /louder also end bundling. Same setting on the web: Admin → Group settings."
        ),
    },
    {
        "name": "group_health", "aliases": [], "scope": "admin", "category": "Settings",
        "args": "", "sample": "/group_health",
        "summary": "Checklist of what needs attention",
        "details": (
            "One list of the chores that slip: no game scheduled, a game with no time or "
            "location, no-shows waiting for review, no UPI set, members owing a lot. "
            "Each item names the command that fixes it. Same list on the web: Admin → Group health."
        ),
    },
    {
        "name": "set_in_for", "aliases": ["sif"], "scope": "admin", "category": "Proxy",
        "args": "name | @username [::N]", "sample": "/sif Alex ::1",
        "summary": "Mark a non-Telegram member as IN",
        "details": (
            "Adds a proxy member to the IN list. Useful for members without Telegram. Their attendance is tracked.\n\n"
            "The name is one word, and nobody else on the list may have it: a second Amit "
            "is refused, so use e.g. Amit-K.\n\n"
            "Adding someone who IS in this Telegram group? Use /sif @username — /buzz and the "
            "reminders then know they're in and don't ping them. A plain name counts as that "
            "member once it's merged with them (web page → Admin → 🧬 Merge identities)."
        ),
    },
    {
        "name": "set_out_for", "aliases": ["sof"], "scope": "admin", "category": "Proxy",
        "args": "name [::N]", "sample": "/sof Alex",
        "summary": "Mark a non-Telegram member as OUT",
        "details": "Adds or moves a proxy member to the OUT list. A new guest needs a name nobody on the list has.",
    },
    {
        "name": "set_maybe_for", "aliases": ["smf"], "scope": "admin", "category": "Proxy",
        "args": "name [::N]", "sample": "/smf Alex",
        "summary": "Mark a non-Telegram member as MAYBE",
        "details": "Adds or moves a proxy member to the MAYBE list. A new guest needs a name nobody on the list has.",
    },
    {
        "name": "templates", "aliases": [], "scope": "admin", "category": "Templates",
        "args": "", "sample": "/templates",
        "summary": "List saved templates",
        "details": "Prints all templates saved for this chat, including any active recurring schedules.",
    },
    {
        "name": "set_template", "aliases": [], "scope": "admin", "category": "Templates",
        "args": 'name "Title" [limit=N] [location=X] [fee=X] [event_day=weekday] [event_time=HH:MM] [offset_days=D] [offset_hours=H] [offset_minutes=M]',
        "sample": '/set_template friday "Friday Football" limit=14 location="Turf 3" fee=200 event_day=friday event_time=19:00',
        "summary": "Create or update a template",
        "details": (
            "Saves a reusable rollcall config. Use /start_template name to spin one up.\n\n"
            "event_day/event_time — when the game itself happens (closes voting on any "
            "rollcall started from this template). offset_days/hours/minutes — alternative "
            "to event_day/time: closes N days/hours/minutes after the rollcall opens, for a "
            "one-off game with no fixed weekday. Use one or the other, not both.\n\n"
            "Auto-start scheduling (when the template repeats and opens automatically) is a "
            "separate step — see /schedule_template."
        ),
    },
    {
        "name": "start_template", "aliases": [], "scope": "admin", "category": "Templates",
        "args": "name [title]", "sample": "/start_template friday",
        "summary": "Start a rollcall from a template",
        "details": "Starts a rollcall with the template's settings. Optional title overrides the template's.",
    },
    {
        "name": "delete_template", "aliases": [], "scope": "admin", "category": "Templates",
        "args": "name", "sample": "/delete_template friday",
        "summary": "Delete a template",
        "details": "Removes the named template. Any active schedule on it is cancelled.",
    },
    {
        "name": "schedule_template", "aliases": [], "scope": "admin", "category": "Templates",
        "args": "name <weekday|daily|monthly|biweekly|off> <HH:MM> [6m|12m|until=YYYY-MM-DD]",
        "sample": "/schedule_template friday friday 18:00",
        "summary": "Schedule auto-start for a template",
        "details": (
            "Weekly:    /schedule_template name <weekday> <HH:MM>\n"
            "Biweekly:  /schedule_template name <weekday> <HH:MM> biweekly\n"
            "Daily:     /schedule_template name daily <HH:MM>\n"
            "Monthly:   /schedule_template name monthly <day> <HH:MM>\n"
            "Disable:   /schedule_template name off\n\n"
            "Add 6m / 12m / until=YYYY-MM-DD anywhere in the command to set when the "
            "schedule auto-disables itself (template stays, only the recurring "
            "schedule turns off) — defaults to 1 year out if omitted, so a schedule "
            "is never accidentally left running for years.\n\n"
            "Also editable self-serve from the group's web page (admin actions → "
            "📋 Templates) — any web admin can do this without server access."
        ),
    },
    {
        "name": "schedule_once", "aliases": [], "scope": "admin", "category": "Templates",
        "args": "<weekday> <HH:MM> \"<Title>\" [limit=N] [location=X] [fee=X] [event_day=X] [event_time=HH:MM] [save_as_template=name]",
        "sample": '/schedule_once tuesday 09:00 "Friday Football" event_day=friday event_time=07:00',
        "summary": "Schedule a one-off auto-start, no template required",
        "details": (
            "For a single event that doesn't repeat — a holiday-shifted game, a "
            "one-time meetup — without creating a permanent template for it.\n\n"
            "<weekday> <HH:MM> is when it OPENS (next occurrence of that weekday). "
            "event_day/event_time (optional) is when it auto-closes, resolved the "
            "same way at open time — 'opens tuesday, closes friday' just works, no "
            "date math needed.\n\n"
            "By default nothing is left behind once it fires — no entry in "
            "/templates. Add save_as_template=name to keep it as a real, reusable "
            "template instead, same choice /src's save_as_template already offers "
            "for an immediate start.\n\n"
            "Shows up under /schedules 🕐 One-time while pending; /cancel_once "
            "cancels it. For something "
            "that repeats every week, use /set_template + /schedule_template instead."
        ),
    },
    {
        "name": "cancel_once", "aliases": [], "scope": "admin", "category": "Templates",
        "args": "", "sample": "/cancel_once",
        "summary": "Cancel a pending one-off before it opens",
        "details": (
            "Lists the rollcalls scheduled with /schedule_once that haven't opened yet, "
            "with a cancel button for each. Asks to confirm, then tells the group. "
            "Nothing is left behind (a save_as_template template is kept). "
            "The same buttons appear under 🕐 One-time in /schedules."
        ),
    },
    {
        "name": "schedules", "aliases": [], "scope": "admin", "category": "Templates",
        "args": "", "sample": "/schedules",
        "summary": "View and toggle schedules",
        "details": "Lists every scheduled template auto-start and lets you toggle them on/off.",
    },
    {
        "name": "delete_user", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "name [::N]", "sample": "/delete_user Alex",
        "summary": "Remove a user from rollcall (asks confirmation)",
        "details": "Removes a member or proxy from any list. Asks for confirmation. Use @username to disambiguate if two users share a first name.",
    },
    {
        "name": "rename", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "<who> <new name>", "sample": "/rename @alex Alex K",
        "summary": "Change a member's or guest's name in this group",
        "details": (
            "• Reply to someone's message with /rename New Name\n"
            "• /rename @username New Name\n"
            "• /rename Old Name = New Name (guests too)\n"
            "• /rename @username off — back to their Telegram name\n\n"
            "The new name shows on lists, teams, stats and dues, in this group only; votes, "
            "games and balances stay with the person. Also on the web page: Admin → Rename people.\n"
            "Two different people under one name? See /split."
        ),
        "menu": False,
    },
    {
        "name": "split", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "<guest> [= <other name> : <game numbers>]", "sample": "/split Alex = Alex K : 12, 15",
        "summary": "One guest name was two people: move some games to the other",
        "details": (
            "• /split Alex — lists Alex's games with their numbers\n"
            "• /split Alex = Alex K : 12, 15 — games 12 and 15 were Alex K's\n\n"
            "Stats, no-shows, late marks and the dues of those games move. "
            "Also on the web page: Admin → Rename people → Two people?"
        ),
        "menu": False,
    },
    {
        "name": "set_status", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "name <in|out|maybe> [::N]", "sample": "/set_status Alex in",
        "summary": "Override a user's status",
        "details": "Moves a user between IN / OUT / MAYBE. Asks for confirmation. Works for proxies too.",
    },
    {
        "name": "buzz", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "[all | pending] [message] [::N]", "sample": '/buzz "anyone in for tomorrow?"',
        "summary": "Ping members who haven't voted",
        "details": (
            "Pings everyone the bot has seen who hasn't voted on ANY currently-active rollcall, "
            "skipping members who stopped answering buzzes (/buzz_mute). "
            "/buzz pending pings everyone who hasn't voted, those members included. "
            "/buzz all pings every member of the group — rollcall or not, voted or not. "
            "Members an admin added with /sif @username, or under a name merged with them, count as voted. "
            "Optional custom message replaces the default. ::N narrows to a specific rollcall. "
            "30-second per-chat cooldown."
        ),
    },
    {
        "name": "buzz_mute", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "[N | off]", "sample": "/buzz_mute 3",
        "summary": "Stop pinging members who never answer buzzes",
        "details": (
            "Members who don't vote after N buzzes in a row (on finished games) are skipped "
            "by /buzz, /auto_buzz and the vote reminders — they've likely stopped using "
            "Telegram or the app. Any vote of theirs brings them back. Default 3; "
            "/buzz_mute off pings everyone. Alone, shows who is skipped."
        ),
        "menu": False,
    },
    {
        "name": "buzz_unmute", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "<name or @username>", "sample": "/buzz_unmute @ravi",
        "summary": "Ping a skipped member again",
        "details": "Clears their unanswered buzzes so /buzz and reminders include them again.",
        "menu": False,
    },
    {
        "name": "auto_buzz", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "<hours | off>", "sample": "/auto_buzz 3",
        "summary": "Auto-ping non-voters before close time",
        "details": (
            "Automatically pings members who haven't voted N hours (1-48) before a "
            "rollcall's scheduled close time. Fires once per rollcall, survives bot "
            "restarts, and is skipped when the IN list is already full. "
            "Only applies to rollcalls with a close time set (/srt or scheduled templates). "
            "/auto_buzz off disables. /auto_buzz alone shows current status."
        ),
    },
    {
        "name": "remind_before_close", "aliases": ["rbc"], "scope": "admin", "category": "User Management",
        "args": "<hours | off>", "sample": "/remind_before_close 2",
        "summary": "DM non-voters before close time",
        "details": (
            "Privately DMs members who haven't voted N hours (1-168) before a "
            "rollcall's scheduled close time — same timing as /auto_buzz, but a "
            "direct message per non-voter instead of a group @-mention. Fires once "
            "per rollcall, survives bot restarts. Only applies to rollcalls with a "
            "close time set (/srt or scheduled templates). Independent of /auto_buzz "
            "— run either, both, or neither. "
            "/remind_before_close off disables. Alone, shows current status."
        ),
    },
    {
        "name": "remind_after_open", "aliases": ["rao"], "scope": "admin", "category": "User Management",
        "args": "<hours | off>", "sample": "/remind_after_open 6",
        "summary": "DM non-voters N hours after a rollcall opens",
        "details": (
            "Privately DMs members who haven't voted N hours (1-168) after a rollcall "
            "starts — works even for rollcalls with no close time set, unlike "
            "/remind_before_close and /auto_buzz. Fires once per rollcall, survives "
            "bot restarts. "
            "/remind_after_open off disables. Alone, shows current status."
        ),
    },
    {
        "name": "set_admins", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "", "sample": "/set_admins",
        "summary": "Enable admin-only mode",
        "details": "After this, only chat admins can run admin commands.",
    },
    {
        "name": "unset_admins", "aliases": [], "scope": "admin", "category": "User Management",
        "args": "", "sample": "/unset_admins",
        "summary": "Disable admin-only mode",
        "details": "Allow non-admins to run admin commands again.",
        "menu": False,
    },
    {
        "name": "toggle_ghost_tracking", "aliases": [], "scope": "admin", "category": "Ghost Tracking",
        "args": "[on|off]", "sample": "/toggle_ghost_tracking on",
        "summary": "Enable / disable ghost tracking",
        "details": "Ghost tracking flags IN-list users who didn't show. After enough misses, the bot asks them to reconfirm next time they vote IN.",
    },
    {
        "name": "late_tags", "aliases": [], "scope": "admin", "category": "Ghost Tracking",
        "args": "[on|off]", "sample": "/late_tags on",
        "summary": "Tag late players and no-shows after the review",
        "details": (
            "After a game, admins mark who came late (⏰) and who didn't show (👻) in the "
            "post-game review — everyone else counts as on time. With late tags on, pressing "
            "Done posts one playful message tagging the late players and the no-shows (a guest "
            "tags whoever added them). On for every group unless switched off; the marks are "
            "recorded either way and show in /stats. In dues groups the penalty panel's late "
            "tiers mark lateness.\n\n"
            "/late_tags — show the setting · /late_tags on · /late_tags off"
        ),
        "menu": False,
    },
    {
        "name": "set_absent_limit", "aliases": [], "scope": "admin", "category": "Ghost Tracking",
        "args": "N", "sample": "/set_absent_limit 2",
        "summary": "Missed sessions before reconfirmation",
        "details": "Sets how many ghosts trigger the reconfirmation prompt. 1 by default — meaning a "
                   "single no-show starts prompting that member on every /in until they attend a "
                   "session that gets reviewed. Raise it to 2-3 if that feels harsh.\n\n"
                   "Absences are forgiven one at a time by /mark_absent (or the prompt after /erc), "
                   "and unreviewed sessions auto-forgive after 7 days.",
    },
    {
        "name": "mark_absent", "aliases": [], "scope": "admin", "category": "Ghost Tracking",
        "args": "", "sample": "/mark_absent",
        "summary": "Review & mark no-shows from a past session",
        "details": "Walks through recently-ended rollcalls and lets you pick who actually didn't show. "
                   "Resets streaks on selected users.\n\n"
                   "The IN list is shown first. Tap '＋ Someone who dropped out late' to also mark "
                   "someone who moved to OUT too late for a replacement to be arranged — that leaves "
                   "the side short just like a no-show does, and it counts as a ghost too.\n\n"
                   "Answering this also FORGIVES everyone you don't select — each of them gets one "
                   "absence removed. That's why it's worth answering even when nobody ghosted: "
                   "'no ghosts' is what clears past absences for the people who did turn up.\n\n"
                   "Sessions left unanswered are auto-treated as 'everyone attended' after 7 days "
                   "(GHOST_AUTOFORGIVE_DAYS), so nobody stays flagged because a session was never "
                   "reviewed — but you can no longer mark no-shows on a session once that happens.",
    },
    {
        "name": "clear_absent", "aliases": [], "scope": "admin", "category": "Ghost Tracking",
        "args": "name", "sample": "/clear_absent Alex",
        "summary": "Reset ghost count for a user",
        "details": "Clears the user's accumulated ghost count back to zero.",
    },
    {
        "name": "audit_log", "aliases": [], "scope": "admin", "category": "Audit",
        "args": "[N]", "sample": "/audit_log 50",
        "summary": "View admin audit log",
        "details": "Paginated list of admin actions: rollcall starts/ends, buzzes, mode toggles, timezone changes, panel ends. Default 15 per page.",
    },
    {
        "name": "api_usage", "aliases": [], "scope": "admin", "category": "API Access",
        "args": "[days]", "sample": "/api_usage 30", "menu": False,
        "summary": "Partner API usage: requests, errors, rate limits per key",
        "details": (
            "How the apps connected to this group use the API, over the last 1, 7, 30 or 90 days "
            "(default 7): total requests, error rate, rate-limited calls and average response time; "
            "each app key (partner, requests, errors, last used); the busiest endpoints; and webhook "
            "deliveries (delivered / failed / retrying).\n\n"
            "The web page shows the same with daily charts: Admin → 🔌 Integrations → Usage. "
            "A partner sees its own key's usage at GET /api/v1/chats/{chat_id}/usage."
        ),
    },
    {
        "name": "gentoken", "aliases": [], "scope": "admin", "category": "API Access",
        "args": "", "sample": "/gentoken",
        "summary": "Generate an API token for scripted/API access",
        "details": (
            "Issues a personal API token scoped to this group (read + vote + admin), "
            "valid for 1 year. The token is sent to you via private DM — never posted in the group.\n\n"
            "Only Telegram group admins (administrator or creator) can run this command.\n\n"
            "For everyday admin tasks, your group's web page (/weblink) now does everything this "
            "token can — no token needed there, just sign in with Telegram. This token is for "
            "your own scripts only.\n\n"
            "Giving access to another app or organisation? Don't share this token — make an app "
            "key instead: web page → Admin → 🔌 Integrations. App keys are scoped (read / vote / "
            "admin), record the partner and agreement, can be limited to the partner's IPs, expire "
            "(you're reminded 14 and 3 days before), can be rotated with a 7-day overlap, and are "
            "revoked on that screen. Developer guide: /help/api on the web.\n\n"
            "Owners can see and revoke /gentoken tokens on the Integrations screen too. When your "
            "token expires, run /gentoken again to get a fresh one."
        ),
    },

    # ──────────────────────── DUES & FUND (user) ────────────────────
    {
        "name": "my_dues", "aliases": ["md"], "scope": "user", "category": "Dues & Fund",
        "args": "", "sample": "/my_dues",
        "summary": "Your outstanding dues and payment history",
        "details": (
            "Shows your current balance and the 5 most recent ledger entries.\n\n"
            "If a UPI address is configured, a pay link is shown when you owe money.\n\n"
            "Send it to me in a private chat for all your groups, game by game: whom to pay, a QR code "
            "for the exact amount, and “I've paid”. The payment is posted in the group."
        ),
    },
    {
        "name": "fund", "aliases": [], "scope": "user", "category": "Dues & Fund",
        "args": "", "sample": "/fund",
        "summary": "Show the Treasury Fund Balance",
        "details": (
            "Displays the total group fund balance — the running total of all "
            "rounding remainders, penalties, subsidies, expenses and top-ups.\n\n"
            "Balance = booked amount; it may not equal actual cash on hand."
        ),
    },
    {
        "name": "fund_history", "aliases": ["fh"], "scope": "user", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "[page|month]", "sample": "/fh 2",
        "summary": "Paginated fund transaction history",
        "details": (
            "Lists fund in/out entries newest first. Pass a page number for older entries.\n\n"
            "/fund_history month posts last month's statement: what came in, what went out, and for what. "
            "It is posted by itself on the 1st."
        ),
    },
    {
        "name": "mark_paid", "aliases": ["paid"], "scope": "user", "category": "Dues & Fund",
        "args": "[name] [amount] [fund] [extra]", "sample": "/paid Alice",
        "summary": "Record a payment received from a member",
        "details": (
            "Records a payment, clearing dues.\n\n"
            "• Admin: can record payment for anyone.\n"
            "• Designated collector (set via /set_collector): can record payment too.\n"
            "• Amount defaults to the member's full outstanding balance.\n"
            "• More than they owe is refused, so a payment isn't recorded twice.\n"
            "  Paid in advance? Add 'extra': it comes off their next game.\n\n"
            "• The game's cost counts as paid to that game's collector, penalties\n"
            "  as paid to Treasury Fund Balance. Add 'fund' if that got all of it.\n\n"
            "Example: /paid Alice 90 · /paid Alice 90 fund\n"
            "• Two people with that name? Nothing is recorded: use @username.\n\n"
            "Run /mark_paid with no arguments (admins and anyone who has collected) "
            "for the \"Who still owes\" panel — tap a name to mark it paid in full, "
            "mark a partial amount, or view their recent ledger history. The same "
            "panel is posted after every game is settled, and from /dues → Who owes."
        ),
    },
    # ──────────────────────── DUES & FUND (admin) ───────────────────
    {
        "name": "settle_dues", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "args": "[subsidy] [::N]", "sample": "/settle_dues",
        "summary": "Financially settle a game — split costs and record shares",
        "details": (
            "Settles the current (or most-recent ended) game:\n"
            "  1. Reads player count from the IN list.\n"
            "  2. Reads ground cost from /ef (first digit group).\n"
            "  3. Splits cost equally; rounds each share UP to the nearest step "
            "(exact unless /set_round_step is used).\n"
            "  4. Rounding surplus goes to the group fund.\n"
            "  5. Optional [subsidy] deducts from fund balance before splitting.\n\n"
            "If an active rollcall is open, it's ended first (stats recorded).\n\n"
            "Run with no args and no active rollcall: if more than one game is "
            "waiting to be settled, shows a picker instead of only ever reaching "
            "the latest one — tap a game to settle it directly. After settling, "
            "any remaining unsettled games are called out so none get forgotten.\n\n"
            "Examples: /settle_dues  |  /settle_dues 60  |  /settle_dues ::2"
        ),
    },
    {
        "name": "mark_late", "aliases": ["ml"], "scope": "admin", "category": "Dues & Fund",
        "args": "player_name minutes", "sample": "/mark_late Alice 20",
        "summary": "Assess a late penalty — tier auto-chosen from minutes",
        "details": (
            "Picks the configured tier whose threshold is ≤ the given minutes "
            "and charges it to the player.\n\n"
            "Configure thresholds with /add_penalty mins:<N>.\n\n"
            "Examples: /mark_late Alice 20  |  /ml Bob 8"
        ),
    },
    {
        "name": "mark_ditch", "aliases": ["mdt"], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "player_name", "sample": "/mark_ditch Bob",
        "summary": "Assess the no-show (ditch) penalty",
        "details": (
            "Uses whichever tier is configured as the ditch tier for this group.\n\n"
            "Set one with: /add_penalty <name> <amount> ditch <description>\n\n"
            "Examples: /mark_ditch Bob  |  /mdt Carol"
        ),
    },
    {
        "name": "mark_penalty", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "tier_name player_name", "sample": "/mark_penalty late_short Alice",
        "summary": "Manual fallback — charge any named tier to a player",
        "details": (
            "Manual fallback when /mark_late or /mark_ditch don't fit.\n\n"
            "Use /penalties to see all defined tiers.\n"
            "Use /add_penalty to create or update a tier.\n\n"
            "Examples: /mark_penalty late_short Alice  |  /mark_penalty no_show Bob"
        ),
    },
    {
        "name": "waive", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "args": "name amount [reason]", "sample": "/waive Alice 75 injured",
        "summary": "Waive part or all of a member's dues",
        "details": (
            "Writes a compensating credit entry. Original entries are never deleted "
            "(append-only ledger).\n\n"
            "Example: /waive Alice 75 injury"
        ),
    },
    {
        "name": "adjust_dues", "aliases": ["adj"], "scope": "admin", "category": "Dues & Fund",
        "args": "name amount [reason]", "sample": "/adjust_dues Alice 300 dues from June games",
        "summary": "Add or credit a balance directly (e.g. dues from before the bot)",
        "details": (
            "Records a balance that didn't come from a tracked game — most often the dues "
            "a group was already carrying before it started using the bot.\n\n"
            "Positive = they owe more. Negative = credit them.\n\n"
            "Affects member balances ONLY; the fund is untouched, because that money never "
            "passed through the fund. Use /fund_topup separately if you also want cash "
            "you've already collected reflected there.\n\n"
            "Append-only like every dues write: to correct a mistake, run it again with the "
            "opposite sign. If the name matches nobody yet it's created as-is — fix a typo "
            "by adjusting it back to zero, or merge it into the right person in the web panel.\n\n"
            "Example: /adjust_dues Alice 300 dues from June games"
        ),
    },
    {
        "name": "import_dues", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "[who gets the money] + one 'name amount [reason]' per line",
        "sample": "/import_dues Sanat sanat@upi",
        "summary": "Bring in dues from before the bot, one member per line",
        "details": (
            "For dues from before this group used the bot. They are added to what people owe "
            "now, so leave out anything the bot already shows.\n\n"
            "Put one person per line under the command:\n\n"
            "/import_dues\n"
            "Alice 300 June games\n"
            "Ravi Kumar 150\n"
            "Bob -50 overpaid\n\n"
            "If all of it is to be paid to one person, say who first: tag them "
            "(/import_dues @sanat), or give a name and UPI ID (/import_dues Sanat sanat@upi; "
            "they needn't be in the group). Reminders, QR codes and payments then say Sanat. "
            "Without a name it goes to Treasury Fund Balance.\n\n"
            "You first see what it does to each balance (Alice: owes ₹100 now → ₹400) and any "
            "name the bot doesn't know. Nothing is added until you tap Add.\n\n"
            "If any line can't be read, nothing is imported — so a typo halfway down can't "
            "leave a half-applied import. Multi-word names work; the amount is the last "
            "number on the line.\n\n"
            "Also on the web page: Dues → Manage dues → Settings → Bring in old balances. "
            "Same rules as /adjust_dues: Treasury Fund Balance doesn't change."
        ),
    },
    {
        "name": "set_collector", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "name [paid] [upi@bank] [::N]", "sample": "/set_collector Ravi paid ravi@upi",
        "summary": "Designate a member as the game's cash collector",
        "details": (
            "Sets the collector for this game. Adding 'paid' means the collector "
            "fronted the ground cost and should be reimbursed when the game is closed.\n\n"
            "Optionally include the collector's UPI (e.g. ravi@upi) — it overrides the "
            "group UPI in the /settle_dues announcement so players pay the right person directly.\n\n"
            "Anyone who has ever collected for this chat can also run /mark_paid "
            "without being a chat admin — that standing doesn't expire when a later "
            "game is closed with a different collector.\n\n"
            "Examples:\n"
            "  /set_collector Ravi\n"
            "  /set_collector Ravi paid\n"
            "  /set_collector Ravi paid ravi@ybl\n"
            "  /set_collector Ravi paid ravi@ybl ::2"
        ),
    },
    {
        "name": "pick_collector", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "[::N]", "sample": "/pick_collector",
        "summary": "Pick the collector from a button panel",
        "details": (
            "Shows the active rollcall's IN members as inline buttons — tap one to "
            "make them the collector. '👥 Someone not playing…' switches the panel "
            "to every known member (e.g. a non-playing venue owner). Only real "
            "Telegram users are shown (proxies can't receive payments).\n\n"
            "If the picked member collected before with a personal UPI, the bot "
            "offers it back: ✅ use it / ✏️ reply with a new one / 🏦 group UPI. "
            "Same effect as /set_collector, one tap instead of typing."
        ),
    },
    {
        "name": "rotate_collector", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "[on | off]", "sample": "/rotate_collector on",
        "summary": "Round-robin collector auto-assignment",
        "details": (
            "When on, /settle_dues with no staged collector automatically assigns "
            "the next IN member in rotation (cycling through real users in a fixed "
            "order) and announces it in the close summary. Manual /set_collector or "
            "/pick_collector always take priority over the rotation. Off by default. "
            "/rotate_collector alone shows current status."
        ),
    },
    {
        "name": "reimburse", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "name amount [reason]", "sample": "/reimburse Ravi 600 fronted ground",
        "summary": "Issue a reimbursement credit to a member",
        "details": "Writes a negative dues entry (credit) for the given amount.",
    },
    {
        "name": "add_adhoc", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "name", "sample": "/add_adhoc NewPlayer",
        "summary": "Someone else played the last settled game: charge them the same",
        "details": (
            "Charges a player who wasn't on the list the same as everyone else, and counts "
            "the game in their stats. The others keep their share; the money goes to the group fund. "
            "Before settling, or for another game: /dues → Settle (or Settled games) → Someone else played."
        ),
    },
    {
        "name": "cancel_game_dues", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "args": "[::N]", "sample": "/cancel_game_dues",
        "summary": "Reverse all share entries for a closed game",
        "details": (
            "Shows a confirm card for the game; tapping it writes compensating entries "
            "that undo what the game still charges (and any collector ground-cost credit). "
            "Payments already recorded remain as credits (they genuinely happened). "
            "Use /settle_dues again to re-close after fixing the event fee or player count. "
            "Games from before /new_season can't be cancelled.\n\n"
            "Defaults to the most recently closed game.\n"
            "Use ::N to target an older game: /cancel_game_dues ::2 cancels the second most recent."
        ),
    },
    {
        "name": "dues", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "args": "", "sample": "/dues",
        "summary": "Everything about dues in one message — settle, who owes, money, settings",
        "details": (
            "One message that changes in place as you tap, so the chat stays quiet:\n"
            "💰 Settle: mark who was late or a no-show, check the sums, settle.\n"
            "💵 Who owes: mark people paid.\n"
            "📒 Money: the fund, everyone's balance, settled games (and reversing one).\n"
            "⚙️ Settings: where game money and fines are paid, penalties, reminders.\n\n"
            "Only results are posted for everyone. The typed dues commands still work (/help admin). "
            "Use /my_dues for your own balance."
        ),
    },
    {
        "name": "log_expense", "aliases": ["le"], "scope": "admin", "category": "Dues & Fund",
        "args": "amount description", "sample": "/le 150 new balls",
        "summary": "Log a fund expenditure",
        "details": "Deducts from the group fund. Example: /le 150 new balls and bibs",
    },
    {
        "name": "fund_topup", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "amount [description]", "sample": "/fund_topup 500 donations",
        "summary": "Manually add money to the group fund",
        "details": "Credits the group fund. Use for special contributions or corrections.",
    },
    {
        "name": "remind_dues", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "args": "", "sample": "/remind_dues",
        "summary": "Post a dues reminder for all members with outstanding balances",
        "details": (
            "One post that tags everyone who owes, with how much and where to pay, and "
            "buttons to see your own part or say you've paid. Nobody gets a private message "
            "too, and a second reminder within 12 hours is refused.\n\n"
            "Every Sunday by itself: /dues_nudges on."
        ),
    },
    {
        "name": "set_upi", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "vpa@bank [all]", "sample": "/set_upi amit@upi",
        "summary": "Set the fallback group UPI for game fee payments",
        "details": (
            "Sets the group-level UPI shown when no per-game collector UPI is set. "
            "Used as a fallback in /settle_dues summaries, /my_dues, and /remind_dues.\n\n"
            "For per-game routing set the collector's UPI via /set_collector.\n"
            "Games already settled keep the address they were settled with; add all to move them too: "
            "/set_upi amit@upi all\n"
            "For penalties and treasury payments use /set_treasury_upi.\n\n"
            "Format: name@bankname  e.g. amit@upi, 9876543210@paytm, squad@hdfc"
        ),
    },
    {
        "name": "set_treasury_upi", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "vpa@bank", "sample": "/set_treasury_upi treasurer@upi",
        "summary": "Set the treasury UPI for penalties and fund payments",
        "details": (
            "Configures a separate UPI address for the group fund/treasury — shown "
            "on penalty announcements (/mark_late, /mark_ditch) and /my_dues when "
            "the treasury UPI differs from the game-fee UPI.\n\n"
            "This keeps game fees (→ collector) and penalty money (→ treasurer) "
            "clearly routed to different people.\n\n"
            "Format: name@bankname  e.g. treasurer@upi, fund@hdfc"
        ),
    },
    {
        "name": "penalties", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "", "sample": "/penalties",
        "summary": "List all defined penalty tiers",
        "details": "Shows all named penalty tiers and their amounts. Use /add_penalty to create or update one.",
    },
    {
        "name": "add_penalty", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "name amount [mins:N] [ditch] [description]",
        "sample": "/add_penalty very_late 100 mins:20 significantly late",
        "summary": "Add or update a penalty tier with optional auto-trigger thresholds",
        "details": (
            "Creates or updates a named penalty tier.\n\n"
            "  mins:<N>  — auto-select via /mark_late when player is ≥N min late\n"
            "  ditch     — mark as the no-show tier used by /mark_ditch\n\n"
            "When updating an existing tier, omitting mins: or ditch preserves "
            "the current values.\n\n"
            "Examples:\n"
            "  /add_penalty slightly_late 50 mins:1 under 15 min late\n"
            "  /add_penalty very_late 100 mins:20 significantly late\n"
            "  /add_penalty no_show 200 ditch missed the game\n"
            "  /add_penalty custom_fine 75 one-off manual tier"
        ),
    },
    {
        "name": "remove_penalty", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "name", "sample": "/remove_penalty early_leave",
        "summary": "Remove a penalty tier",
        "details": "Deletes the named tier. Existing ledger entries using this tier are unaffected.",
    },
    {
        "name": "set_round_step", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "step", "sample": "/set_round_step 5",
        "summary": "Set the per-head fee rounding step",
        "details": (
            "Shares are exact to the paisa (₹171.43) unless you set a step; then each is "
            "rounded UP to a multiple of it and the extra goes to the group fund.\n\n"
            "Example: /set_round_step 5 rounds up to the next ₹5; "
            "/set_round_step exact turns rounding off."
        ),
    },
    {
        "name": "currency", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "args": "[code]", "sample": "/currency USD",
        "summary": "Set the group's currency (₹, $, €, £ …)",
        "details": (
            "Shows or sets the currency every amount in this group is in — dues, fund, "
            "penalties, fees. INR (₹, with paise) unless changed.\n\n"
            "Codes: INR USD EUR GBP AUD CAD NZD SGD AED CHF ZAR JPY LKR NPR PKR BDT. "
            "Currencies with cents accept amounts like 12.50.\n\n"
            "Only before the group has any money on record: once there are dues or fund "
            "entries, the currency stays (the ledger is permanent). UPI payment links are "
            "offered for INR only.\n\n"
            "Example: /currency EUR"
        ),
        "menu": False,
    },
    {
        "name": "enable_dues", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "args": "", "sample": "/enable_dues",
        "summary": "Enable Dues & Treasury for this group",
        "details": (
            "Turns on the Dues & Treasury feature for this group. All dues commands "
            "(/settle_dues, /my_dues, /fund, etc.) are blocked until this is run.\n\n"
            "Seeds default penalty tiers and opens the guided setup card "
            "(/dues_setup) so UPI and rounding get configured up front.\n"
            "Existing ledger data is preserved if re-enabled after /disable_dues. "
            "Enabling starts a fresh dues period: games ended before this moment "
            "(or while dues was disabled) are never offered for settlement."
        ),
    },
    {
        "name": "new_season", "aliases": ["dues_reset"], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "", "sample": "/new_season",
        "summary": "Close the season — reset all balances to ₹0",
        "details": (
            "Zeroes every member balance and (optionally) the fund, then starts a "
            "fresh dues season. Nothing is deleted — clearing is done with "
            "compensating ledger entries and announced in the chat, so full history "
            "is preserved (outstanding money is FORGIVEN, not collected).\n\n"
            "Blocked while unsettled games exist. The confirm card asks whether the "
            "fund carries forward or is zeroed. Also useful after a trial period: "
            "experiment with dues, then /new_season for a clean start."
        ),
    },
    {
        "name": "dues_setup", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "", "sample": "/dues_setup",
        "summary": "Show the dues setup status card",
        "details": (
            "Live checklist of the group's Dues & Treasury configuration: group UPI, "
            "treasury UPI, penalty tiers, and rounding step. '💳 Set UPI now' lets you "
            "reply with the VPA instead of typing /set_upi; '🔄 Re-check' re-renders "
            "the card as items turn green. Opens automatically after /enable_dues."
        ),
    },
    {
        "name": "dues_nudges", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "[on | off]", "sample": "/dues_nudges on",
        "summary": "Weekly automatic dues reminders",
        "details": (
            "When on, one post every Sunday evening tags everyone who owes, with the "
            "amount and where to pay — the same as /remind_dues. Nothing is sent when "
            "everyone is settled, or when you reminded them in the last two days. "
            "On for groups that turn dues on for the first time. "
            "/dues_nudges alone shows current status."
        ),
    },
    {
        "name": "disable_dues", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "", "sample": "/disable_dues",
        "summary": "Disable Dues & Treasury for this group",
        "details": (
            "Turns off all Dues & Treasury commands for this group. "
            "Existing ledger data is preserved — nothing is deleted. "
            "Re-enable at any time with /enable_dues."
        ),
    },
    {
        "name": "dues_snapshot", "aliases": ["ds"], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "", "sample": "/dues_snapshot",
        "summary": "Post current dues state to the group",
        "details": (
            "Posts a formatted summary of the current dues state to the group:\n"
            "• Outstanding balances (who owes what)\n"
            "• Credits and settled members\n"
            "• Last game closed (title, per-head, player count)\n"
            "• Current fund balance\n\n"
            "Use this as a weekly checkpoint or any time you want the group "
            "to see the current picture. Alias: /ds"
        ),
    },
    {
        "name": "dues_export", "aliases": ["de"], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "", "sample": "/dues_export",
        "summary": "Export dues ledger as a CSV file",
        "details": (
            "Sends a .csv file to the chat with all member balances:\n"
            "name, user_id, balance, status, last_entry_type, last_entry_date\n\n"
            "status = owed | credit | settled\n\n"
            "People who share a name are shown with their username, e.g. Amit (amit_k).\n\n"
            "Use this as an offline backup or to share with members who want "
            "a spreadsheet view. Open in Google Sheets or Excel. Alias: /de"
        ),
    },
    {
        "name": "dues_record", "aliases": [], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; switch in /dues → Settings
        "args": "[on | off | email | email off]", "sample": "/dues_record",
        "summary": "The file your dues can be rebuilt from if the bot is ever lost",
        "details": (
            "One file with every balance, payment, penalty and fund entry. It opens in "
            "Excel or Google Sheets, so you always know who owes what, bot or no bot.\n\n"
            "It is on for every group with dues: on Sunday evening the dues reminder "
            "carries the file. If no reminder goes out and money moved, the file is "
            "posted alone, silently. In between, the server's copy is kept up to date.\n\n"
            "• /dues_record — post it now\n"
            "• /dues_record on | off — send it to this chat on Sundays or not\n"
            "• /dues_record email — also email it to you on Sundays (needs an email "
            "linked to your account; 'email off' stops it)\n\n"
            "Also on the web page: Dues → Manage dues → Settings → Records. If the data "
            "is ever lost, the server's owner puts it back with scripts/restore_dues_record.py."
        ),
    },
    {
        "name": "dues_report", "aliases": ["dr"], "scope": "admin", "category": "Dues & Fund",
        "menu": False,  # typed-only; reachable from the /dues hub
        "args": "[weekly|off]", "sample": "/dues_report weekly",
        "summary": "Enable/disable the weekly auto-posted dues snapshot",
        "details": (
            "Controls the automatic weekly dues snapshot posted to the group:\n\n"
            "  /dues_report weekly  — enable (posts every Sunday >= 20:00 local time)\n"
            "  /dues_report off     — disable\n"
            "  /dues_report         — show current status\n\n"
            "When enabled, the bot automatically posts the full dues state (same as "
            "/dues_snapshot) every Sunday evening. Useful as a regular group reminder "
            "without manual admin effort. Alias: /dr"
        ),
    },

    # ────────────────────────── SUPER ADMIN ─────────────────────────
    {
        "name": "health", "aliases": [], "scope": "super_admin", "category": "Super Admin",
        "args": "", "sample": "/health",
        "summary": "Bot, database and backup status",
        "details": (
            "Bot-owner only. Reports database connectivity, background-task "
            "liveness, and — most usefully — how old the newest database "
            "backup is. Checking from Telegram means you don't need shell "
            "access to find out whether backups are still running."
        ),
    },
    {
        "name": "broadcast", "aliases": [], "scope": "super_admin", "category": "Super Admin",
        "args": '"message"', "sample": '/broadcast "scheduled maintenance tonight"',
        "summary": "Send a message to all bot chats",
        "details": "Bot-owner only. Broadcasts a message to every chat the bot is in. Use sparingly.",
    },
    {
        "name": "gifs", "aliases": [], "scope": "super_admin", "category": "Super Admin",
        "args": "[add <https link> [name]]", "sample": "/gifs",
        "summary": "Choose the GIFs for the after-game late / no-show post",
        "details": (
            "Bot-owner only, in a private chat with the bot. One list of GIFs for every group's "
            "post after the game review — late players and no-shows alike. Each post shows ONE GIF, "
            "picked at random from the switched-on ones; with none switched on it's plain text. "
            "Keep one switched on to always show that one.\n\n"
            "• Send the bot a GIF in private → ✅ Add.\n"
            "• /gifs → the list: 👁 preview, ⏸ switch off / ▶ on, 🗑 remove.\n"
            "• /gifs add <https link> [name] → Telegram is asked to show it to you first; "
            "a link it can't use is not added.\n"
            "Also on the web page (home → 🎞 Tag-post GIFs), owner only."
        ),
    },
]


# ── Lookup helpers ────────────────────────────────────────────────────────

# Build once at import time.
_BY_NAME = {c["name"]: c for c in COMMANDS}
_BY_ALIAS = {}
for _c in COMMANDS:
    for _a in _c.get("aliases", []):
        _BY_ALIAS[_a] = _c


def lookup_command(name: str):
    """Return the command entry for `name` or any alias, or None.
    Strips a leading slash and lowercases. Handles 'srt' as well as 'set_rollcall_time'."""
    if not name:
        return None
    key = name.strip().lstrip('/').lower()
    return _BY_NAME.get(key) or _BY_ALIAS.get(key)


def all_names_and_aliases():
    """Flat list of every name + alias — used by the fuzzy suggester."""
    out = []
    for c in COMMANDS:
        out.append(c["name"])
        out.extend(c.get("aliases", []))
    return out


# ── Category order (for /help layout) ─────────────────────────────────────

# Order each category appears in the rendered /help. Categories not listed
# here fall to the bottom in COMMANDS order.
USER_CATEGORY_ORDER = ["Vote", "View Lists", "Stats & History", "Dues & Fund", "Settings"]
ADMIN_CATEGORY_ORDER = [
    "Rollcall", "Settings", "Proxy", "Templates",
    "User Management", "Ghost Tracking", "Dues & Fund", "Audit", "API Access", "Super Admin",
]

# Visual marker per category. The Telegram BotCommand menu is one flat list
# with no headers, so each menu summary is prefixed with its category emoji
# to keep the groups scannable; /help uses the same emoji on its headings.
CATEGORY_EMOJI = {
    "Vote": "🗳",
    "View Lists": "📋",
    "Stats & History": "📊",
    "Settings": "⚙️",
    "Rollcall": "📣",
    "Proxy": "👥",
    "Templates": "🗓",
    "User Management": "🛂",
    "Ghost Tracking": "👻",
    "Audit": "🔍",
    "API Access": "🔑",
    "Dues & Fund": "💰",
    "Super Admin": "🛡",
}


def menu_entries(scope, category_order):
    """(name, marked summary) pairs for the Telegram BotCommand menu:
    commands of `scope` (typed-only ones left out), grouped by category in `category_order` (registry
    order within a category, unknown categories last), each summary prefixed
    with its category emoji."""
    cmds = [c for c in COMMANDS if c["scope"] == scope and c.get("menu", True)]
    rank = {cat: i for i, cat in enumerate(category_order)}
    cmds.sort(key=lambda c: rank.get(c["category"], len(rank)))
    return [
        (c["name"], f"{CATEGORY_EMOJI.get(c['category'], '▪️')} {c['summary']}")
        for c in cmds
    ]


def commands_for_scope(scope_set):
    """Return commands whose scope is in `scope_set`, preserving original order
    inside their category. `scope_set` is e.g. {"user"} or {"user", "admin", "super_admin"}."""
    return [c for c in COMMANDS if c["scope"] in scope_set]
