from datetime import timedelta
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock
from unittest.mock import patch

import discord
import pytest

from security.anti_raid import AntiRaid, AntiRaidIncidentView
from events.member_events import MemberEvents


def build_anti_raid(config_overrides=None):
    settings = {
        "enabled": True,
        "max_joins": 100,
        "time_window": 10,
        "pattern_window": 60,
        "pattern_min_accounts": 3,
        "registration_date_min_accounts": 3,
        "recent_account_days": 7,
        "name_similarity_threshold": 0.86,
        "lockdown_duration": 300,
        "pause_invites": True,
        "auto_moderation": True,
        "mention_limit": 5,
    }
    if config_overrides:
        settings.update(config_overrides)
    config = SimpleNamespace(
        is_enabled=lambda *keys: True,
        get_security_config=lambda name: settings,
        get_channel=lambda name: None,
    )
    bot = SimpleNamespace(
        user=SimpleNamespace(id=1),
        is_protection_enabled=lambda guild_id: True,
    )
    return AntiRaid(bot, None, config)


def make_member(guild, member_id, name, created_at, avatar_key=None):
    avatar = SimpleNamespace(key=avatar_key) if avatar_key else None
    return SimpleNamespace(
        id=member_id,
        guild=guild,
        bot=False,
        display_name=name,
        created_at=created_at,
        avatar=avatar,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("members", "expected_reason"),
    [
        (
            [
                ("RaidCrew1", "2026-12-01", "avatar-a"),
                ("RaidCrew2", "2026-12-02", "avatar-b"),
                ("RaidCrew3", "2026-12-03", "avatar-c"),
            ],
            "похожие имена участников",
        ),
        (
            [
                ("MemberOne", "2026-12-01", "shared-avatar"),
                ("MemberTwo", "2026-12-02", "shared-avatar"),
                ("MemberThree", "2026-12-03", "shared-avatar"),
            ],
            "совпадают пользовательские аватары",
        ),
        (
            [
                ("FreshA", "2026-12-20", None),
                ("FreshB", "2026-12-20", None),
                ("FreshC", "2026-12-20", None),
            ],
            "совпадает дата регистрации молодых аккаунтов",
        ),
    ],
)
async def test_detects_join_cohort_patterns_without_banning(members, expected_reason):
    anti_raid = build_anti_raid()
    anti_raid.handle_raid = AsyncMock()
    guild = SimpleNamespace(id=77)
    current_time = discord.utils.utcnow()

    for member_id, (name, created_date, avatar_key) in enumerate(members, start=10):
        created_at = current_time - timedelta(days=1)
        if created_date == "2026-12-20":
            created_at = current_time.replace(hour=12, minute=0, second=0, microsecond=0)
        member = make_member(guild, member_id, name, created_at, avatar_key)
        await anti_raid.check_join(member)

    anti_raid.handle_raid.assert_awaited_once()
    assert expected_reason in anti_raid.handle_raid.await_args.args[2]
    followup = make_member(
        guild,
        99,
        "RaidCrew4",
        current_time - timedelta(days=1),
        "avatar-d",
    )
    assert not await anti_raid.check_join(followup)
    anti_raid.handle_raid.assert_awaited_once()


@pytest.mark.asyncio
async def test_raid_pauses_invites_and_configures_native_automod():
    anti_raid = build_anti_raid()
    created_rules = []

    async def create_automod_rule(**kwargs):
        created_rules.append(kwargs)
        return SimpleNamespace(
            trigger=kwargs["trigger"],
            creator_id=anti_raid.bot.user.id,
        )

    guild = SimpleNamespace(
        id=77,
        name="Fake guild",
        edit=AsyncMock(return_value=None),
        fetch_automod_rules=AsyncMock(return_value=[]),
        create_automod_rule=AsyncMock(side_effect=create_automod_rule),
        get_channel=lambda channel_id: None,
    )

    await anti_raid.handle_raid(guild, 6, ("похожие имена участников",))

    guild.edit.assert_awaited_once()
    invite_pause = guild.edit.await_args.kwargs["invites_disabled_until"]
    assert invite_pause.tzinfo is not None
    assert invite_pause > discord.utils.utcnow()
    assert guild.create_automod_rule.await_count == 2
    assert {
        rule["trigger"].type for rule in created_rules
    } == {
        discord.AutoModRuleTriggerType.spam,
        discord.AutoModRuleTriggerType.mention_spam,
    }
    mention_rule = next(
        rule
        for rule in created_rules
        if rule["trigger"].type == discord.AutoModRuleTriggerType.mention_spam
    )
    assert mention_rule["trigger"].mention_raid_protection
    assert mention_rule["trigger"].mention_limit == 5
    assert mention_rule["enabled"]


@pytest.mark.asyncio
async def test_user_owned_automod_rule_is_not_modified_or_duplicated():
    anti_raid = build_anti_raid()
    user_rule = SimpleNamespace(
        trigger=discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.spam),
        creator_id=200,
        enabled=True,
        actions=[
            discord.AutoModRuleAction(
                type=discord.AutoModRuleActionType.block_message,
            ),
        ],
        edit=AsyncMock(),
    )
    created_rules = []

    async def create_automod_rule(**kwargs):
        created_rules.append(kwargs)
        return SimpleNamespace(trigger=kwargs["trigger"], creator_id=1)

    guild = SimpleNamespace(
        id=77,
        fetch_automod_rules=AsyncMock(return_value=[user_rule]),
        create_automod_rule=AsyncMock(side_effect=create_automod_rule),
    )

    configured = await anti_raid.ensure_automod_rules(
        guild,
        anti_raid.config.get_security_config("anti_raid"),
    )

    assert configured
    user_rule.edit.assert_not_awaited()
    guild.create_automod_rule.assert_awaited_once()
    assert created_rules[0]["trigger"].type == discord.AutoModRuleTriggerType.mention_spam


@pytest.mark.asyncio
async def test_raid_join_still_runs_member_verification_and_logging():
    guild = SimpleNamespace(id=77)
    member = SimpleNamespace(id=10, guild=guild, bot=False)
    config = SimpleNamespace(get_role=lambda name: None)
    db = SimpleNamespace(is_blacklisted=AsyncMock(return_value=None))
    anti_raid = SimpleNamespace(check_join=AsyncMock(return_value=False))
    anti_bot = SimpleNamespace(check_bot_join=AsyncMock(return_value=True))
    advanced_protection = SimpleNamespace(
        check_fake_account=AsyncMock(return_value=False),
        check_suspicious_nickname=AsyncMock(return_value=False),
    )
    events = MemberEvents(
        SimpleNamespace(is_protection_enabled=lambda guild_id: True),
        db,
        config,
        None,
        anti_bot,
        anti_raid,
        advanced_protection,
        None,
        None,
        None,
    )
    events.log_member_join = AsyncMock()

    with patch("events.member_events.datetime") as mocked_datetime:
        mocked_datetime.utcnow.return_value = discord.utils.utcnow().replace(hour=12)
        await events.on_member_join(member)

    anti_raid.check_join.assert_awaited_once_with(member)
    events.log_member_join.assert_awaited_once_with(member)


def make_message(guild, member_id, channel_id, content, created_at=None, poll=None):
    member = SimpleNamespace(
        id=member_id,
        bot=False,
        guild=guild,
        created_at=created_at or discord.utils.utcnow() - timedelta(days=400),
        guild_permissions=SimpleNamespace(administrator=False, manage_messages=False),
        timeout=AsyncMock(),
        joined_at=discord.utils.utcnow() - timedelta(days=2),
    )
    return SimpleNamespace(
        id=member_id * 100 + channel_id,
        guild=guild,
        author=member,
        channel=SimpleNamespace(id=channel_id),
        content=content,
        poll=poll,
        delete=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_cross_channel_detector_requires_four_similar_messages_in_three_channels():
    anti_raid = build_anti_raid()
    anti_raid._mitigate_message = AsyncMock()
    guild = SimpleNamespace(id=77)

    for channel_id in (1, 2, 3):
        assert await anti_raid.check_message(
            make_message(guild, 300, channel_id, "visit this new community today")
        )

    assert not await anti_raid.check_message(
        make_message(guild, 300, 1, "visit this new community today")
    )
    anti_raid._mitigate_message.assert_awaited_once()
    assert anti_raid._mitigate_message.await_args.kwargs["activate_raid"]


@pytest.mark.asyncio
async def test_cross_channel_message_window_expires():
    anti_raid = build_anti_raid()
    anti_raid._mitigate_message = AsyncMock()
    guild = SimpleNamespace(id=77)

    with patch(
        "security.anti_raid.time.monotonic",
        side_effect=(100.0, 100.1, 100.2, 111.0),
    ):
        for channel_id in (1, 2, 3, 1):
            assert await anti_raid.check_message(
                make_message(guild, 301, channel_id, "same repeated message")
            )

    anti_raid._mitigate_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_dormant_aged_account_invite_triggers_timeout_path():
    anti_raid = build_anti_raid()
    anti_raid._mitigate_message = AsyncMock()
    guild = SimpleNamespace(id=77)
    first_message = make_message(guild, 302, 1, "hello there")
    await anti_raid.check_message(first_message)
    anti_raid._member_activity[(guild.id, first_message.author.id)].last_message_at = (
        time.monotonic() - 4 * 3600
    )

    invite_message = make_message(
        guild,
        302,
        2,
        "join https://discord.gg/example",
    )
    assert not await anti_raid.check_message(invite_message)
    anti_raid._mitigate_message.assert_awaited_once()
    assert not anti_raid._mitigate_message.await_args.kwargs["activate_raid"]


def test_unicode_obfuscation_detects_zero_width_and_mixed_scripts():
    zero_width = "ordinary\u200b\u200b text"
    mixed_scripts = "paypal p\u0430yp\u0430l"

    assert "невидимые управляющие символы" in AntiRaid._unicode_anomalies(zero_width)
    assert "смешение похожих алфавитов" in AntiRaid._unicode_anomalies(mixed_scripts)


@pytest.mark.asyncio
async def test_newcomer_poll_is_deleted_and_logged_without_continuing_message_pipeline():
    anti_raid = build_anti_raid()
    anti_raid._delete_message = AsyncMock(return_value=True)
    anti_raid._record_newcomer_violation = AsyncMock()
    guild = SimpleNamespace(id=77)
    message = make_message(guild, 303, 1, "poll", poll=object())
    message.author.joined_at = discord.utils.utcnow() - timedelta(hours=1)

    assert not await anti_raid.check_newcomer_message(message)
    anti_raid._delete_message.assert_awaited_once()
    anti_raid._record_newcomer_violation.assert_awaited_once()


@pytest.mark.asyncio
async def test_newcomer_public_thread_is_removed():
    anti_raid = build_anti_raid()
    anti_raid._record_newcomer_violation = AsyncMock()
    member = SimpleNamespace(
        id=304,
        bot=False,
        joined_at=discord.utils.utcnow() - timedelta(hours=1),
    )
    guild = SimpleNamespace(id=77, get_member=lambda member_id: member)
    thread = SimpleNamespace(
        id=900,
        guild=guild,
        owner_id=member.id,
        type=discord.ChannelType.public_thread,
        delete=AsyncMock(),
    )

    assert not await anti_raid.check_newcomer_thread(thread)
    thread.delete.assert_awaited_once()
    anti_raid._record_newcomer_violation.assert_awaited_once()


@pytest.mark.asyncio
async def test_incident_buttons_require_moderation_permission():
    anti_raid = build_anti_raid()
    anti_raid.config.get_channel = lambda name: 123
    anti_raid._private_moderator_channel = lambda guild: object()
    view = AntiRaidIncidentView(anti_raid, 77, (305,))
    response = SimpleNamespace(send_message=AsyncMock())
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=77),
        channel_id=123,
        user=SimpleNamespace(guild_permissions=SimpleNamespace(moderate_members=False)),
        response=response,
    )

    assert not await view._authorize(interaction, "moderate_members")
    response.send_message.assert_awaited_once()
    assert "anti_raid:rollback_mode" not in {
        item.custom_id for item in view.children
    }


@pytest.mark.asyncio
async def test_rollback_restores_invites_and_disables_only_tracked_automod_rules():
    anti_raid = build_anti_raid()
    guild_id = 77
    rule = SimpleNamespace(
        id=500,
        creator_id=anti_raid.bot.user.id,
        edit=AsyncMock(),
    )
    guild = SimpleNamespace(
        id=guild_id,
        edit=AsyncMock(),
        fetch_automod_rules=AsyncMock(return_value=[rule]),
    )
    anti_raid._original_invite_pause[guild_id] = None
    anti_raid._incident_automod_rules[guild_id] = {rule.id}
    anti_raid._active_raids[guild_id] = 100.0

    await anti_raid.rollback_incident_mode(guild)

    guild.edit.assert_awaited_once_with(
        invites_disabled_until=None,
        reason="Anti-Raid: модератор откатил режим инцидента",
    )
    rule.edit.assert_awaited_once_with(
        enabled=False,
        reason="Anti-Raid: модератор откатил режим инцидента",
    )
    assert guild_id not in anti_raid._active_raids


def test_raid_incidents_are_not_logged_to_public_channels():
    anti_raid = build_anti_raid()
    anti_raid.config.get_channel = lambda name: 123
    channel = SimpleNamespace(
        permissions_for=lambda role: SimpleNamespace(view_channel=True)
    )
    guild = SimpleNamespace(
        id=77,
        default_role=object(),
        get_channel=lambda channel_id: channel,
    )

    assert anti_raid._private_moderator_channel(guild) is None
