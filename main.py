import os
import random
import string
import logging
import time
from datetime import datetime, timezone, timedelta

import discord
from discord.ext import commands
from discord import app_commands

import requests
import psycopg2
from psycopg2.pool import SimpleConnectionPool


# =========================================================
# VERSION
# =========================================================

SCRIPT_VERSION = "v4.0 - Railway Roblox Group Bot"


# =========================================================
# ENV VARIABLES
# =========================================================

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
ROBLOX_COOKIE = os.getenv("ROBLOX_SECURITY")
ROBLOX_GROUP_ID = os.getenv("ROBLOX_GROUP_ID")
ALLOWED_ROLE_ID = int(os.getenv("ALLOWED_ROLE_ID", "0"))
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))

MAX_KEYS_PER_GENERATE = int(os.getenv("MAX_KEYS_PER_GENERATE", "25"))
COMMAND_COOLDOWN_SECONDS = int(os.getenv("COMMAND_COOLDOWN_SECONDS", "5"))

if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is missing")

if not ROBLOX_COOKIE:
    raise RuntimeError("ROBLOX_SECURITY is missing")

if not ROBLOX_GROUP_ID:
    raise RuntimeError("ROBLOX_GROUP_ID is missing")

if not ALLOWED_ROLE_ID:
    raise RuntimeError("ALLOWED_ROLE_ID is missing")


# =========================================================
# LOGGING
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("railway-roblox-bot")


# =========================================================
# DATABASE
# =========================================================

db_pool = SimpleConnectionPool(
    minconn=1,
    maxconn=8,
    dsn=DATABASE_URL,
    sslmode="require"
)


def db_execute(query, params=None, fetchone=False, fetchall=False):
    conn = None

    try:
        conn = db_pool.getconn()

        with conn.cursor() as cur:
            cur.execute(query, params or ())

            result = None

            if fetchone:
                result = cur.fetchone()

            if fetchall:
                result = cur.fetchall()

            conn.commit()
            return result

    except Exception:
        if conn:
            conn.rollback()
        logger.exception("Database error")
        return None

    finally:
        if conn:
            db_pool.putconn(conn)


def setup_database():
    db_execute("""
    CREATE TABLE IF NOT EXISTS keys (
        key_code TEXT PRIMARY KEY,
        used BOOLEAN DEFAULT FALSE,
        created_by_discord_id BIGINT,
        created_by_discord_name TEXT,
        used_by_discord_id BIGINT,
        used_by_discord_name TEXT,
        used_for_roblox_username TEXT,
        used_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    """)

    db_execute("""
    CREATE TABLE IF NOT EXISTS command_logs (
        id SERIAL PRIMARY KEY,
        command_name TEXT NOT NULL,
        discord_user_id BIGINT,
        discord_username TEXT,
        roblox_username TEXT,
        details TEXT,
        success BOOLEAN DEFAULT FALSE,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    """)

    db_execute("""
    CREATE TABLE IF NOT EXISTS roblox_ranks_cache (
        role_id BIGINT PRIMARY KEY,
        role_name TEXT NOT NULL,
        rank_number INTEGER NOT NULL,
        updated_at TIMESTAMPTZ DEFAULT NOW()
    );
    """)

    db_execute("""
    CREATE TABLE IF NOT EXISTS premium_keys (
        key_code TEXT PRIMARY KEY,
        duration_code TEXT NOT NULL,
        duration_label TEXT NOT NULL,
        used BOOLEAN DEFAULT FALSE,
        created_by_discord_id BIGINT,
        created_by_discord_name TEXT,
        used_by_discord_id BIGINT,
        used_by_discord_name TEXT,
        used_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    """)

    db_execute("""
    CREATE TABLE IF NOT EXISTS guild_premium (
        guild_id BIGINT PRIMARY KEY,
        guild_name TEXT,
        premium_key TEXT,
        activated_by_discord_id BIGINT,
        activated_by_discord_name TEXT,
        activated_at TIMESTAMPTZ DEFAULT NOW(),
        expires_at TIMESTAMPTZ,
        active BOOLEAN DEFAULT TRUE
    );
    """)

    db_execute("""
    CREATE TABLE IF NOT EXISTS anti_abuse_logs (
        id SERIAL PRIMARY KEY,
        discord_user_id BIGINT,
        discord_username TEXT,
        command_name TEXT,
        reason TEXT,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    """)

    db_execute("CREATE INDEX IF NOT EXISTS idx_keys_used ON keys(used);")
    db_execute("CREATE INDEX IF NOT EXISTS idx_logs_command ON command_logs(command_name);")
    db_execute("CREATE INDEX IF NOT EXISTS idx_premium_keys_used ON premium_keys(used);")
    db_execute("CREATE INDEX IF NOT EXISTS idx_guild_premium_active ON guild_premium(active);")

    logger.info("Database setup completed")


# =========================================================
# DISCORD SETUP
# =========================================================

intents = discord.Intents.default()
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree


# =========================================================
# SIMPLE ANTI-ABUSE / COOLDOWN
# =========================================================

user_cooldowns = {}


def cooldown_allowed(user_id, command_name):
    now = time.time()
    key = f"{user_id}:{command_name}"

    last_used = user_cooldowns.get(key, 0)

    if now - last_used < COMMAND_COOLDOWN_SECONDS:
        return False

    user_cooldowns[key] = now
    return True


def save_anti_abuse_log(interaction, command_name, reason):
    db_execute("""
    INSERT INTO anti_abuse_logs (
        discord_user_id,
        discord_username,
        command_name,
        reason
    )
    VALUES (%s, %s, %s, %s);
    """, (
        interaction.user.id,
        str(interaction.user),
        command_name,
        reason
    ))


# =========================================================
# EMBEDS / RESPONSES
# =========================================================

def make_embed(title, description, color=discord.Color.blue()):
    return discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=datetime.now(timezone.utc)
    )


async def safe_send(interaction, title, description, color=discord.Color.blue(), ephemeral=True):
    embed = make_embed(title, description, color)

    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=ephemeral)

    except Exception:
        logger.exception("Could not send Discord response")


async def send_log(message=None, embed=None):
    if not LOG_CHANNEL_ID:
        return

    try:
        channel = bot.get_channel(LOG_CHANNEL_ID)

        if not channel:
            return

        if embed:
            await channel.send(embed=embed)
        else:
            await channel.send(message)

    except Exception:
        logger.exception("Could not send log message")


def has_allowed_role(member):
    if not hasattr(member, "roles"):
        return False

    return any(role.id == ALLOWED_ROLE_ID for role in member.roles)


async def require_staff(interaction, command_name):
    if not cooldown_allowed(interaction.user.id, command_name):
        save_anti_abuse_log(interaction, command_name, "Cooldown")
        await safe_send(
            interaction,
            "Slow down",
            f"Please wait a few seconds before using `/{command_name}` again.",
            discord.Color.orange()
        )
        return False

    if not has_allowed_role(interaction.user):
        save_anti_abuse_log(interaction, command_name, "Missing allowed role")
        await safe_send(
            interaction,
            "Permission denied",
            "You do not have the required Discord role to use this command.",
            discord.Color.red()
        )
        return False

    return True


# =========================================================
# DATABASE HELPERS - KEYS
# =========================================================

def generate_random_key(length=16):
    chars = string.ascii_uppercase + string.digits
    return "".join(random.choice(chars) for _ in range(length))


def normal_key_exists(key_code):
    row = db_execute(
        "SELECT used FROM keys WHERE key_code = %s;",
        (key_code,),
        fetchone=True
    )

    if row is None:
        return None

    return row[0]


def insert_normal_key(key_code, interaction):
    db_execute("""
    INSERT INTO keys (
        key_code,
        used,
        created_by_discord_id,
        created_by_discord_name
    )
    VALUES (%s, FALSE, %s, %s);
    """, (
        key_code,
        interaction.user.id,
        str(interaction.user)
    ))


def set_normal_key_used(key_code, interaction, roblox_username):
    db_execute("""
    UPDATE keys
    SET used = TRUE,
        used_by_discord_id = %s,
        used_by_discord_name = %s,
        used_for_roblox_username = %s,
        used_at = NOW()
    WHERE key_code = %s;
    """, (
        interaction.user.id,
        str(interaction.user),
        roblox_username,
        key_code
    ))


def wipe_all_normal_keys():
    db_execute("DELETE FROM keys;")


def get_active_normal_keys():
    rows = db_execute("""
    SELECT key_code, created_at
    FROM keys
    WHERE used = FALSE
    ORDER BY created_at DESC;
    """, fetchall=True)

    return rows or []


# =========================================================
# DATABASE HELPERS - PREMIUM
# =========================================================

def duration_to_expiry(duration_code):
    now = datetime.now(timezone.utc)

    duration_code = duration_code.lower()

    if duration_code == "1m":
        return now + timedelta(days=30), "1 month"

    if duration_code == "3m":
        return now + timedelta(days=90), "3 months"

    if duration_code == "6m":
        return now + timedelta(days=180), "6 months"

    if duration_code == "12m":
        return now + timedelta(days=365), "12 months"

    if duration_code == "perm":
        return None, "Permanent"

    return None, None


def premium_key_exists(key_code):
    row = db_execute(
        "SELECT used FROM premium_keys WHERE key_code = %s;",
        (key_code,),
        fetchone=True
    )

    if row is None:
        return None

    return row[0]


def insert_premium_key(key_code, duration_code, duration_label, interaction):
    db_execute("""
    INSERT INTO premium_keys (
        key_code,
        duration_code,
        duration_label,
        used,
        created_by_discord_id,
        created_by_discord_name
    )
    VALUES (%s, %s, %s, FALSE, %s, %s);
    """, (
        key_code,
        duration_code,
        duration_label,
        interaction.user.id,
        str(interaction.user)
    ))


def get_active_premium_keys():
    rows = db_execute("""
    SELECT key_code, duration_label, created_at
    FROM premium_keys
    WHERE used = FALSE
    ORDER BY created_at DESC;
    """, fetchall=True)

    return rows or []


def set_premium_key_used(key_code, interaction):
    db_execute("""
    UPDATE premium_keys
    SET used = TRUE,
        used_by_discord_id = %s,
        used_by_discord_name = %s,
        used_at = NOW()
    WHERE key_code = %s;
    """, (
        interaction.user.id,
        str(interaction.user),
        key_code
    ))


def remove_premium_key(key_code):
    db_execute("DELETE FROM premium_keys WHERE key_code = %s;", (key_code,))


def activate_guild_premium(interaction, key_code, expires_at):
    db_execute("""
    INSERT INTO guild_premium (
        guild_id,
        guild_name,
        premium_key,
        activated_by_discord_id,
        activated_by_discord_name,
        activated_at,
        expires_at,
        active
    )
    VALUES (%s, %s, %s, %s, %s, NOW(), %s, TRUE)
    ON CONFLICT (guild_id)
    DO UPDATE SET
        guild_name = EXCLUDED.guild_name,
        premium_key = EXCLUDED.premium_key,
        activated_by_discord_id = EXCLUDED.activated_by_discord_id,
        activated_by_discord_name = EXCLUDED.activated_by_discord_name,
        activated_at = NOW(),
        expires_at = EXCLUDED.expires_at,
        active = TRUE;
    """, (
        interaction.guild.id,
        interaction.guild.name,
        key_code,
        interaction.user.id,
        str(interaction.user),
        expires_at
    ))


def get_guild_premium(guild_id):
    return db_execute("""
    SELECT active, expires_at, premium_key
    FROM guild_premium
    WHERE guild_id = %s;
    """, (
        guild_id,
    ), fetchone=True)


def remove_guild_premium(guild_id):
    db_execute("""
    UPDATE guild_premium
    SET active = FALSE
    WHERE guild_id = %s;
    """, (
        guild_id,
    ))


def is_guild_premium(guild_id):
    row = get_guild_premium(guild_id)

    if not row:
        return False

    active, expires_at, premium_key = row

    if not active:
        return False

    if expires_at is None:
        return True

    if expires_at > datetime.now(timezone.utc):
        return True

    remove_guild_premium(guild_id)
    return False


# =========================================================
# COMMAND LOGGING
# =========================================================

def log_command(command_name, interaction, roblox_username=None, details=None, success=False):
    db_execute("""
    INSERT INTO command_logs (
        command_name,
        discord_user_id,
        discord_username,
        roblox_username,
        details,
        success
    )
    VALUES (%s, %s, %s, %s, %s, %s);
    """, (
        command_name,
        interaction.user.id,
        str(interaction.user),
        roblox_username,
        details,
        success
    ))


# =========================================================
# ROBLOX API
# =========================================================

def roblox_request_with_xcsrf(method, url, json_data=None):
    headers = {
        "Cookie": f".ROBLOSECURITY={ROBLOX_COOKIE}",
        "Content-Type": "application/json"
    }

    try:
        response = requests.request(
            method,
            url,
            headers=headers,
            json=json_data,
            timeout=15
        )

        if response.status_code == 403 and "X-CSRF-TOKEN" in response.headers:
            headers["X-CSRF-TOKEN"] = response.headers["X-CSRF-TOKEN"]

            response = requests.request(
                method,
                url,
                headers=headers,
                json=json_data,
                timeout=15
            )

        return response

    except requests.RequestException:
        logger.exception("Roblox request failed")
        return None


def get_user_id(username):
    try:
        response = requests.post(
            "https://users.roblox.com/v1/usernames/users",
            json={
                "usernames": [username],
                "excludeBannedUsers": False
            },
            timeout=15
        )

        if response.status_code != 200:
            return None

        data = response.json()

        if not data.get("data"):
            return None

        return data["data"][0]["id"]

    except Exception:
        logger.exception("Could not fetch Roblox user id")
        return None


def accept_group_request(user_id):
    url = f"https://groups.roblox.com/v1/groups/{ROBLOX_GROUP_ID}/join-requests/users/{user_id}"
    response = roblox_request_with_xcsrf("POST", url)

    return bool(response and response.status_code == 200)


def kick_from_group(user_id):
    url = f"https://groups.roblox.com/v1/groups/{ROBLOX_GROUP_ID}/users/{user_id}"
    response = roblox_request_with_xcsrf("DELETE", url)

    return bool(response and response.status_code == 200)


def get_group_roles():
    url = f"https://groups.roblox.com/v1/groups/{ROBLOX_GROUP_ID}/roles"
    response = roblox_request_with_xcsrf("GET", url)

    if not response or response.status_code != 200:
        return []

    try:
        roles = response.json().get("roles", [])
        roles = sorted(roles, key=lambda r: r["rank"])

        for role in roles:
            db_execute("""
            INSERT INTO roblox_ranks_cache (
                role_id,
                role_name,
                rank_number,
                updated_at
            )
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (role_id)
            DO UPDATE SET
                role_name = EXCLUDED.role_name,
                rank_number = EXCLUDED.rank_number,
                updated_at = NOW();
            """, (
                role["id"],
                role["name"],
                role["rank"]
            ))

        return roles

    except Exception:
        logger.exception("Could not parse Roblox roles")
        return []


def get_user_role_in_group(user_id):
    url = f"https://groups.roblox.com/v2/users/{user_id}/groups/roles"
    response = roblox_request_with_xcsrf("GET", url)

    if not response or response.status_code != 200:
        return None

    try:
        data = response.json().get("data", [])

        for group_data in data:
            if str(group_data["group"]["id"]) == str(ROBLOX_GROUP_ID):
                return group_data["role"]

        return None

    except Exception:
        logger.exception("Could not get user role")
        return None


def set_user_role(user_id, role_id):
    url = f"https://groups.roblox.com/v1/groups/{ROBLOX_GROUP_ID}/users/{user_id}"

    response = roblox_request_with_xcsrf(
        "PATCH",
        url,
        json_data={"roleId": int(role_id)}
    )

    return bool(response and response.status_code == 200)


def check_roblox_login():
    try:
        response = requests.post(
            "https://auth.roblox.com/v2/logout",
            headers={"Cookie": f".ROBLOSECURITY={ROBLOX_COOKIE}"},
            timeout=15
        )

        return response.status_code in [200, 403]

    except Exception:
        logger.exception("Could not check Roblox cookie")
        return False


# =========================================================
# AUTOCOMPLETE
# =========================================================

async def rank_autocomplete(interaction: discord.Interaction, current: str):
    roles = get_group_roles()

    choices = []

    for role in roles:
        label = f"{role['name']} - Rank {role['rank']}"

        if current.lower() in label.lower():
            choices.append(
                app_commands.Choice(
                    name=label[:100],
                    value=str(role["id"])
                )
            )

    return choices[:25]


async def premium_duration_autocomplete(interaction: discord.Interaction, current: str):
    options = [
        app_commands.Choice(name="1 month", value="1m"),
        app_commands.Choice(name="3 months", value="3m"),
        app_commands.Choice(name="6 months", value="6m"),
        app_commands.Choice(name="12 months", value="12m"),
        app_commands.Choice(name="Permanent", value="perm"),
    ]

    return [
        option for option in options
        if current.lower() in option.name.lower() or current.lower() in option.value.lower()
    ][:25]


# =========================================================
# EVENTS
# =========================================================

@bot.event
async def on_ready():
    try:
        setup_database()
        get_group_roles()

        await tree.sync()

        logger.info("===================================")
        logger.info(f"Bot started: {SCRIPT_VERSION}")
        logger.info(f"Logged in as {bot.user} | ID: {bot.user.id}")

        if check_roblox_login():
            logger.info("Roblox cookie works")
        else:
            logger.error("Roblox cookie is invalid")

        logger.info("Slash commands synced")
        logger.info("===================================")

        await send_log(f"✅ Bot restarted and is now running `{SCRIPT_VERSION}`")

    except Exception:
        logger.exception("Error during on_ready")


@bot.event
async def on_command_error(ctx, error):
    logger.exception("Prefix command error")


# =========================================================
# SLASH COMMANDS
# =========================================================

@tree.command(name="cmds", description="Show all commands")
async def cmds(interaction: discord.Interaction):
    text = """
**Available commands:**

**Normal keys**
`/generatekey <amount>` - Generate Roblox group keys.
`/wipekeys` - Delete all normal keys.
`/activekeys` - Show all unused normal keys.
`/key <key> <username>` - Use a key to accept a Roblox user into the group.

**Roblox group**
`/kick <username>` - Kick a Roblox user from the group.
`/rank <username> <rank>` - Set a user to a selected Roblox group rank.
`/memberinfo <username>` - Show Roblox group info about a user.

**Premium**
`/generatepremiumkey <duration>` - Generate a premium key.
`/activepremiumkeys` - Show unused premium keys.
`/redeempremium <key>` - Activate premium for this Discord server.
`/premiumstatus` - Show premium status for this server.
`/removepremium` - Remove premium from this server.
`/removepremiumkey <key>` - Delete an unused premium key.
"""

    await safe_send(
        interaction,
        "Commands",
        text,
        discord.Color.blue(),
        ephemeral=True
    )


@tree.command(name="generatekey", description="Generate new Roblox group keys")
@app_commands.describe(amount="Number of keys to generate")
async def generatekey(interaction: discord.Interaction, amount: int):
    await interaction.response.defer(ephemeral=True)

    if not await require_staff(interaction, "generatekey"):
        return

    if amount < 1:
        await safe_send(
            interaction,
            "Invalid amount",
            "You must generate at least `1` key.",
            discord.Color.red()
        )
        return

    if amount > MAX_KEYS_PER_GENERATE:
        await safe_send(
            interaction,
            "Too many keys",
            f"You can generate max `{MAX_KEYS_PER_GENERATE}` keys at once.",
            discord.Color.red()
        )
        return

    try:
        new_keys = []

        for _ in range(amount):
            new_key = generate_random_key()

            while normal_key_exists(new_key) is not None:
                new_key = generate_random_key()

            insert_normal_key(new_key, interaction)
            new_keys.append(new_key)

        embed = discord.Embed(
            title="Generated Keys",
            color=discord.Color.green(),
            timestamp=datetime.now(timezone.utc)
        )

        for key_code in new_keys:
            embed.add_field(
                name="Key",
                value=f"```{key_code}```",
                inline=False
            )

        try:
            await interaction.user.send(embed=embed)

            await safe_send(
                interaction,
                "Keys generated",
                "The keys have been generated and sent to your DM.",
                discord.Color.green()
            )

        except discord.Forbidden:
            await safe_send(
                interaction,
                "DM blocked",
                "The keys were created, but I could not DM you. Enable DMs and try again.",
                discord.Color.red()
            )

        log_command("generatekey", interaction, details=f"Generated {amount} keys", success=True)
        await send_log(f"🔑 {interaction.user.mention} generated `{amount}` normal key(s).")

    except Exception:
        logger.exception("generatekey failed")

        await safe_send(
            interaction,
            "Something went wrong",
            "The bot could not generate keys right now. Try again.",
            discord.Color.red()
        )


@tree.command(name="wipekeys", description="Wipe all normal keys")
async def wipekeys(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    if not await require_staff(interaction, "wipekeys"):
        return

    try:
        wipe_all_normal_keys()

        await safe_send(
            interaction,
            "Keys wiped",
            "All normal keys have been deleted from the database.",
            discord.Color.green()
        )

        log_command("wipekeys", interaction, details="Wiped all normal keys", success=True)
        await send_log(f"🧹 {interaction.user.mention} wiped all normal keys.")

    except Exception:
        logger.exception("wipekeys failed")

        await safe_send(
            interaction,
            "Something went wrong",
            "The bot could not wipe keys right now.",
            discord.Color.red()
        )


@tree.command(name="activekeys", description="Show all unused normal keys")
async def activekeys(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    if not await require_staff(interaction, "activekeys"):
        return

    rows = get_active_normal_keys()

    if not rows:
        await safe_send(
            interaction,
            "Active keys",
            "There are no active normal keys.",
            discord.Color.orange()
        )
        return

    description = ""

    for row in rows[:50]:
        key_code = row[0]
        description += f"`{key_code}`\n"

    if len(rows) > 50:
        description += f"\nShowing 50 of {len(rows)} keys."

    await safe_send(
        interaction,
        "Active normal keys",
        description,
        discord.Color.blue()
    )


@tree.command(name="key", description="Use a key to accept a Roblox user into the group")
@app_commands.describe(
    key="The key to use",
    username="Roblox username"
)
async def key(interaction: discord.Interaction, key: str, username: str):
    await interaction.response.defer(ephemeral=True)

    if not cooldown_allowed(interaction.user.id, "key"):
        save_anti_abuse_log(interaction, "key", "Cooldown")
        await safe_send(
            interaction,
            "Slow down",
            "Please wait a few seconds before using `/key` again.",
            discord.Color.orange()
        )
        return

    key = key.strip().upper()
    username = username.strip()

    used_status = normal_key_exists(key)

    if used_status is None:
        await safe_send(
            interaction,
            "Invalid key",
            "That key does not exist. Check the key and try again.",
            discord.Color.red()
        )
        return

    if used_status is True:
        await safe_send(
            interaction,
            "Key already used",
            "That key has already been used and cannot be used again.",
            discord.Color.red()
        )
        return

    user_id = get_user_id(username)

    if not user_id:
        await safe_send(
            interaction,
            "Roblox user not found",
            f"I could not find a Roblox user named `{username}`.",
            discord.Color.red()
        )
        return

    success = accept_group_request(user_id)

    if success:
        set_normal_key_used(key, interaction, username)

        await safe_send(
            interaction,
            "Accepted",
            f"`{username}` has been accepted into the Roblox group.",
            discord.Color.green(),
            ephemeral=False
        )

        log_command("key", interaction, roblox_username=username, details=f"Used key {key}", success=True)
        await send_log(f"✅ `{username}` was accepted with key `{key}` by {interaction.user.mention}.")

    else:
        await safe_send(
            interaction,
            "Could not accept user",
            (
                f"I found `{username}`, but I could not accept the user into the group.\n\n"
                "Possible reasons:\n"
                "- The user has not requested to join the Roblox group.\n"
                "- The Roblox cookie is invalid.\n"
                "- The bot account does not have permission in the group."
            ),
            discord.Color.red()
        )

        log_command("key", interaction, roblox_username=username, details="Failed to accept join request", success=False)


@tree.command(name="kick", description="Kick a Roblox user from the group")
@app_commands.describe(username="Roblox username")
async def kick(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)

    if not await require_staff(interaction, "kick"):
        return

    username = username.strip()

    user_id = get_user_id(username)

    if not user_id:
        await safe_send(
            interaction,
            "Roblox user not found",
            f"I could not find a Roblox user named `{username}`.",
            discord.Color.red()
        )
        return

    success = kick_from_group(user_id)

    if success:
        await safe_send(
            interaction,
            "User kicked",
            f"`{username}` has been kicked from the Roblox group.",
            discord.Color.green(),
            ephemeral=False
        )

        log_command("kick", interaction, roblox_username=username, details="Kicked from group", success=True)
        await send_log(f"🚫 `{username}` was kicked by {interaction.user.mention}.")

    else:
        await safe_send(
            interaction,
            "Could not kick user",
            (
                f"I could not kick `{username}`.\n\n"
                "Possible reasons:\n"
                "- The user is not in the group.\n"
                "- The Roblox account does not have permission to kick this rank.\n"
                "- The Roblox cookie is invalid."
            ),
            discord.Color.red()
        )

        log_command("kick", interaction, roblox_username=username, details="Kick failed", success=False)


@tree.command(name="rank", description="Set a Roblox user's rank")
@app_commands.describe(
    username="Roblox username",
    rank="Choose a rank from the Roblox group"
)
@app_commands.autocomplete(rank=rank_autocomplete)
async def rank(interaction: discord.Interaction, username: str, rank: str):
    await interaction.response.defer(ephemeral=True)

    if not await require_staff(interaction, "rank"):
        return

    username = username.strip()

    try:
        role_id = int(rank)
    except ValueError:
        await safe_send(
            interaction,
            "Invalid rank",
            "Please choose a rank from the autocomplete list.",
            discord.Color.red()
        )
        return

    roles = get_group_roles()
    role_obj = next((role for role in roles if int(role["id"]) == role_id), None)

    if not role_obj:
        await safe_send(
            interaction,
            "Rank not found",
            "That rank could not be found in the Roblox group. Try again.",
            discord.Color.red()
        )
        return

    user_id = get_user_id(username)

    if not user_id:
        await safe_send(
            interaction,
            "Roblox user not found",
            f"I could not find a Roblox user named `{username}`.",
            discord.Color.red()
        )
        return

    success = set_user_role(user_id, role_id)

    if success:
        await safe_send(
            interaction,
            "Rank updated",
            f"`{username}` has been set to `{role_obj['name']}` - Rank `{role_obj['rank']}`.",
            discord.Color.green(),
            ephemeral=False
        )

        log_command(
            "rank",
            interaction,
            roblox_username=username,
            details=f"Set rank to {role_obj['name']} ({role_obj['rank']})",
            success=True
        )

        await send_log(
            f"⭐ `{username}` was ranked to `{role_obj['name']}` "
            f"(Rank `{role_obj['rank']}`) by {interaction.user.mention}."
        )

    else:
        await safe_send(
            interaction,
            "Could not set rank",
            (
                f"I could not rank `{username}` to `{role_obj['name']}`.\n\n"
                "Possible reasons:\n"
                "- The Roblox account does not have permission to set this rank.\n"
                "- The user is not in the group.\n"
                "- The selected rank is higher than the bot account can manage.\n"
                "- The Roblox cookie is invalid."
            ),
            discord.Color.red()
        )

        log_command("rank", interaction, roblox_username=username, details="Rank failed", success=False)


@tree.command(name="memberinfo", description="Show Roblox group info about a user")
@app_commands.describe(username="Roblox username")
async def memberinfo(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)

    if not cooldown_allowed(interaction.user.id, "memberinfo"):
        save_anti_abuse_log(interaction, "memberinfo", "Cooldown")
        await safe_send(
            interaction,
            "Slow down",
            "Please wait a few seconds before using `/memberinfo` again.",
            discord.Color.orange()
        )
        return

    username = username.strip()

    user_id = get_user_id(username)

    if not user_id:
        await safe_send(
            interaction,
            "Roblox user not found",
            f"I could not find a Roblox user named `{username}`.",
            discord.Color.red()
        )
        return

    role = get_user_role_in_group(user_id)

    embed = discord.Embed(
        title=f"Member info: {username}",
        color=discord.Color.blue(),
        timestamp=datetime.now(timezone.utc)
    )

    embed.add_field(name="Roblox User ID", value=str(user_id), inline=False)

    if role:
        embed.add_field(
            name="Group role",
            value=f"{role['name']} - Rank {role['rank']}",
            inline=False
        )
    else:
        embed.add_field(
            name="Group role",
            value="This user is not in the group, or role information is unavailable.",
            inline=False
        )

    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    except Exception:
        logger.exception("Could not send memberinfo response")


# =========================================================
# PREMIUM COMMANDS
# =========================================================

@tree.command(name="generatepremiumkey", description="Generate a premium key")
@app_commands.describe(duration="Premium duration")
@app_commands.autocomplete(duration=premium_duration_autocomplete)
async def generatepremiumkey(interaction: discord.Interaction, duration: str):
    await interaction.response.defer(ephemeral=True)

    if not await require_staff(interaction, "generatepremiumkey"):
        return

    expires_at, duration_label = duration_to_expiry(duration)

    if duration_label is None:
        await safe_send(
            interaction,
            "Invalid duration",
            "Choose one of: `1m`, `3m`, `6m`, `12m`, `perm`.",
            discord.Color.red()
        )
        return

    key_code = "PREM-" + generate_random_key(20)

    while premium_key_exists(key_code) is not None:
        key_code = "PREM-" + generate_random_key(20)

    insert_premium_key(key_code, duration, duration_label, interaction)

    embed = discord.Embed(
        title="Premium key generated",
        color=discord.Color.green(),
        timestamp=datetime.now(timezone.utc)
    )

    embed.add_field(name="Key", value=f"```{key_code}```", inline=False)
    embed.add_field(name="Duration", value=duration_label, inline=False)

    try:
        await interaction.user.send(embed=embed)

        await safe_send(
            interaction,
            "Premium key generated",
            "The premium key has been sent to your DM.",
            discord.Color.green()
        )

    except discord.Forbidden:
        await safe_send(
            interaction,
            "DM blocked",
            f"Premium key generated, but I could not DM you.\n\nKey:\n```{key_code}```",
            discord.Color.orange()
        )

    log_command("generatepremiumkey", interaction, details=f"Duration {duration_label}", success=True)
    await send_log(f"💎 {interaction.user.mention} generated a premium key for `{duration_label}`.")


@tree.command(name="activepremiumkeys", description="Show unused premium keys")
async def activepremiumkeys(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    if not await require_staff(interaction, "activepremiumkeys"):
        return

    rows = get_active_premium_keys()

    if not rows:
        await safe_send(
            interaction,
            "Active premium keys",
            "There are no unused premium keys.",
            discord.Color.orange()
        )
        return

    description = ""

    for row in rows[:30]:
        key_code, duration_label, created_at = row
        description += f"`{key_code}` - {duration_label}\n"

    if len(rows) > 30:
        description += f"\nShowing 30 of {len(rows)} keys."

    await safe_send(
        interaction,
        "Active premium keys",
        description,
        discord.Color.blue()
    )


@tree.command(name="redeempremium", description="Redeem a premium key for this Discord server")
@app_commands.describe(key="Premium key")
async def redeempremium(interaction: discord.Interaction, key: str):
    await interaction.response.defer(ephemeral=True)

    if not cooldown_allowed(interaction.user.id, "redeempremium"):
        save_anti_abuse_log(interaction, "redeempremium", "Cooldown")
        await safe_send(
            interaction,
            "Slow down",
            "Please wait a few seconds before using `/redeempremium` again.",
            discord.Color.orange()
        )
        return

    if not interaction.guild:
        await safe_send(
            interaction,
            "Server only",
            "Premium keys can only be redeemed inside a Discord server.",
            discord.Color.red()
        )
        return

    key = key.strip().upper()

    row = db_execute("""
    SELECT used, duration_code, duration_label
    FROM premium_keys
    WHERE key_code = %s;
    """, (
        key,
    ), fetchone=True)

    if not row:
        await safe_send(
            interaction,
            "Invalid premium key",
            "That premium key does not exist.",
            discord.Color.red()
        )
        return

    used, duration_code, duration_label = row

    if used:
        await safe_send(
            interaction,
            "Premium key already used",
            "That premium key has already been used.",
            discord.Color.red()
        )
        return

    expires_at, _ = duration_to_expiry(duration_code)

    activate_guild_premium(interaction, key, expires_at)
    set_premium_key_used(key, interaction)

    if expires_at:
        expiry_text = expires_at.strftime("%Y-%m-%d %H:%M UTC")
    else:
        expiry_text = "Never expires"

    await safe_send(
        interaction,
        "Premium activated",
        f"Premium has been activated for this server.\n\nDuration: `{duration_label}`\nExpires: `{expiry_text}`",
        discord.Color.green(),
        ephemeral=False
    )

    log_command("redeempremium", interaction, details=f"Redeemed premium key {key}", success=True)
    await send_log(f"💎 Premium activated in `{interaction.guild.name}` by {interaction.user.mention}.")


@tree.command(name="premiumstatus", description="Show premium status for this server")
async def premiumstatus(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    if not interaction.guild:
        await safe_send(
            interaction,
            "Server only",
            "This command can only be used inside a Discord server.",
            discord.Color.red()
        )
        return

    row = get_guild_premium(interaction.guild.id)

    if not row:
        await safe_send(
            interaction,
            "Premium status",
            "This server does not have premium.",
            discord.Color.orange()
        )
        return

    active, expires_at, premium_key = row

    if not is_guild_premium(interaction.guild.id):
        await safe_send(
            interaction,
            "Premium status",
            "Premium is inactive or expired for this server.",
            discord.Color.orange()
        )
        return

    if expires_at:
        expiry_text = expires_at.strftime("%Y-%m-%d %H:%M UTC")
    else:
        expiry_text = "Never expires"

    await safe_send(
        interaction,
        "Premium status",
        f"Premium is active.\n\nExpires: `{expiry_text}`",
        discord.Color.green()
    )


@tree.command(name="removepremium", description="Remove premium from this server")
async def removepremium(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    if not await require_staff(interaction, "removepremium"):
        return

    if not interaction.guild:
        await safe_send(
            interaction,
            "Server only",
            "This command can only be used inside a Discord server.",
            discord.Color.red()
        )
        return

    remove_guild_premium(interaction.guild.id)

    await safe_send(
        interaction,
        "Premium removed",
        "Premium has been removed from this server.",
        discord.Color.green()
    )

    log_command("removepremium", interaction, details="Removed guild premium", success=True)
    await send_log(f"💎 Premium removed from `{interaction.guild.name}` by {interaction.user.mention}.")


@tree.command(name="removepremiumkey", description="Delete an unused premium key")
@app_commands.describe(key="Premium key to remove")
async def removepremiumkey(interaction: discord.Interaction, key: str):
    await interaction.response.defer(ephemeral=True)

    if not await require_staff(interaction, "removepremiumkey"):
        return

    key = key.strip().upper()

    exists = premium_key_exists(key)

    if exists is None:
        await safe_send(
            interaction,
            "Premium key not found",
            "That premium key does not exist.",
            discord.Color.red()
        )
        return

    if exists is True:
        await safe_send(
            interaction,
            "Key already used",
            "This premium key has already been used. Used keys are kept for logging.",
            discord.Color.red()
        )
        return

    remove_premium_key(key)

    await safe_send(
        interaction,
        "Premium key removed",
        f"Premium key `{key}` has been deleted.",
        discord.Color.green()
    )

    log_command("removepremiumkey", interaction, details=f"Removed premium key {key}", success=True)
    await send_log(f"🗑️ Premium key `{key}` removed by {interaction.user.mention}.")


# =========================================================
# START BOT
# =========================================================

bot.run(DISCORD_TOKEN)
