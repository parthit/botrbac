"""Key names, limits and the few fixed values the stored records share."""

KEY_PREFIX = "sdm:"
ALLOWLIST_KEY = "allowlist"
# Items this person lets other people's assistants read (see external.py). Kept apart from
# ALLOWLIST_KEY so an item can be shared with paired people without the owner's own bot
# seeing it, and the reverse.
EXTERNAL_ALLOWLIST_KEY = "ext_allowlist"
# Named roles (agent_roles.py): each is a part of ALLOWLIST_KEY with its own ceiling.
AGENT_ROLES_KEY = "agent_roles"
# Who may read an external entry: AUDIENCE_LINKED is anyone with an active pairing with
# the owner; otherwise the entry names the people (a tuple of emails) who may read it.
AUDIENCE_LINKED = "linked"
# What the people who can see an external entry may do with it.
ACCESS_READ = "read"
ACCESS_EDIT = "edit"
# What this person's assistants may read in Notion (chosen on Files, "From Notion").
NOTION_ALLOWLIST_KEY = "notion_allowlist"
# What this person's assistants may read in OneDrive (chosen on Files, "From OneDrive").
ONEDRIVE_ALLOWLIST_KEY = "onedrive_allowlist"
# The X accounts and lists this person's assistants may read (chosen on Files, "From X").
TWITTER_ALLOWLIST_KEY = "twitter_allowlist"
# What this person's assistants may do on X (read, search, post, reply, like, repost),
# one field per action: "on" or "off". Chosen on Files, "From X".
TWITTER_ACTIONS_KEY = "twitter_actions"
# The Gmail labels this person's assistants may read (chosen on Files, "From Gmail").
GMAIL_ALLOWLIST_KEY = "gmail_allowlist"
# The Google calendars this person's assistants may read (chosen on Files, Google Calendar).
GOOGLE_CALENDAR_ALLOWLIST_KEY = "google_calendar_allowlist"
# The mail folders and the calendars this person's assistants may use in Outlook (chosen on
# Files, "Outlook" and "Outlook Calendar").
OUTLOOK_ALLOWLIST_KEY = "outlook_allowlist"
OUTLOOK_CALENDAR_ALLOWLIST_KEY = "outlook_calendar_allowlist"
# Keys (apikeys/service.py): the API keys this person saved, each sealed, with its limits;
# the endpoints their assistants found, asked for or were refused; and the assistants' notes.
API_KEYS_KEY = "api_keys"
API_KEY_ENDPOINTS_KEY = "api_key_endpoints"
API_KEY_NOTES_KEY = "api_key_notes"
ACTIVITY_KEY = "activity"
# Changes (writes, dashboard actions, messages): kept apart so reads cannot push them out.
ACTIVITY_CHANGES_KEY = "activity:changes"
ACTIVITY_MAX = 500
# Which of plans, the board and checkouts this person's assistants have used, so their
# tools stay listed (tool_listing.TeamworkUse): names with commas, or empty for none.
TEAMWORK_USED_KEY = "teamwork:used"
# "1" from this person's first handoff on, so their assistants list its tools.
HANDOFFS_USED_KEY = "handoffs:used"
# "1" once this person or somebody they are paired with set up a shared task list with them,
# so that only their pages look whether something on it waits.
SHARED_LISTS_KEY = "handoffs:lists"
# A paired person's repeated call is written to the owner's Activity this often.
GUEST_ROW_EVERY = 3600
OWNER_TOKEN_KEY = "vault:owner_refresh_token"  # noqa: S105 - a key name
# A short hash of the stored Drive refresh token that Google last refused to renew. It
# names one token, so connecting again (a new token) leaves it matching nothing.
OWNER_ENDED_KEY = "vault:owner_ended"
BOT_TOKEN_KEY = "vault:bot_refresh_token"  # noqa: S105 - a key name
NOTION_TOKEN_KEY = "vault:notion_token"  # noqa: S105 - a key name
ONEDRIVE_TOKEN_KEY = "vault:onedrive_token"  # noqa: S105 - a key name
TWITTER_TOKEN_KEY = "vault:twitter_token"  # noqa: S105 - a key name
GMAIL_TOKEN_KEY = "vault:gmail_token"  # noqa: S105 - a key name
GOOGLE_CALENDAR_TOKEN_KEY = "vault:google_calendar_token"  # noqa: S105 - a key name
OUTLOOK_TOKEN_KEY = "vault:outlook_token"  # noqa: S105 - a key name
OUTLOOK_CALENDAR_TOKEN_KEY = "vault:outlook_calendar_token"  # noqa: S105 - a key name
# A random value that changes whenever a Notion, OneDrive, X, Gmail or Calendar connection is
# made or ended. A token refresh reads it before calling the service and checks it again around
# its write, so a refresh that finishes after a disconnect (or a new connection) cannot bring
# the old connection back (TokenVault.set_notion / set_onedrive / set_twitter with `epoch`).
NOTION_EPOCH_KEY = "vault:notion_epoch"
ONEDRIVE_EPOCH_KEY = "vault:onedrive_epoch"
TWITTER_EPOCH_KEY = "vault:twitter_epoch"
GMAIL_EPOCH_KEY = "vault:gmail_epoch"
GOOGLE_CALENDAR_EPOCH_KEY = "vault:google_calendar_epoch"
OUTLOOK_EPOCH_KEY = "vault:outlook_epoch"
OUTLOOK_CALENDAR_EPOCH_KEY = "vault:outlook_calendar_epoch"
USERS_INDEX = "users:index"
REDIS_IMPORT_FLAG = "sdm:meta:redis_admin_imported"  # on the raw store, not the sdm: view
REDIS_IMPORT_LOCK = "sdm:meta:redis_admin_import_lock"  # same raw store; expires if a copy dies
REDIS_IMPORT_LOCK_TTL = 120
