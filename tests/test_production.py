import asyncio
import signal
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from events.guild_events import GuildEvents
from main import create_intents, run_bot
from security.anti_nuke import AntiNuke


def test_required_discord_intents_are_enabled():
    intents = create_intents()

    assert intents.guilds
    assert intents.members
    assert intents.moderation
    assert intents.webhooks
    assert intents.guild_messages
    assert intents.guild_reactions
    assert intents.message_content
    assert not intents.presences


@pytest.mark.asyncio
async def test_fake_bulk_channel_deletions_trigger_containment_without_api_calls():
    now = discord.utils.utcnow()
    actor = SimpleNamespace(id=42)
    entries = [
        SimpleNamespace(
            id=entry_id,
            action=discord.AuditLogAction.channel_delete,
            created_at=now - timedelta(seconds=entry_id),
            target=SimpleNamespace(id=100 + entry_id),
            user=actor,
        )
        for entry_id in range(1, 4)
    ]

    class FakeGuild:
        id = 77
        owner_id = 99
        me = SimpleNamespace(
            guild_permissions=SimpleNamespace(view_audit_log=True),
        )

        def audit_logs(self, *, limit, after):
            async def iterate():
                for entry in entries:
                    if entry.created_at >= after:
                        yield entry

            return iterate()

    guild = FakeGuild()
    config_data = {
        "max_channels_delete": 100,
        "time_window": 60,
        "risk_window": 60,
        "risk_threshold": 5,
        "ban_risk_threshold": 20,
        "risk_points": {"channels_delete": 2},
    }
    config = SimpleNamespace(
        is_enabled=lambda *keys: True,
        get_security_config=lambda name: config_data,
    )
    db = SimpleNamespace(
        track_nuke_action=AsyncMock(return_value=1),
        track_nuke_risk=AsyncMock(side_effect=[2, 4, 6]),
    )
    bot = SimpleNamespace(
        user=SimpleNamespace(id=1),
        is_protection_enabled=lambda guild_id: True,
    )
    anti_nuke = AntiNuke(bot, db, config)
    anti_nuke.handle_nuke_attempt = AsyncMock()
    events = GuildEvents(bot, db, config, anti_nuke, None, None)

    for entry in entries:
        await events.on_guild_channel_delete(
            SimpleNamespace(id=entry.target.id, guild=guild)
        )

    db.track_nuke_action.assert_awaited()
    db.track_nuke_risk.assert_awaited()
    anti_nuke.handle_nuke_attempt.assert_awaited_once()
    assert anti_nuke.handle_nuke_attempt.await_args.args[4] == 6
    assert anti_nuke.handle_nuke_attempt.await_args.kwargs["ban_user"] is False


@pytest.mark.asyncio
async def test_sigterm_cancels_gateway_and_closes_bot(monkeypatch):
    loop = asyncio.get_running_loop()
    signal_handlers = {}
    removed_signals = []

    def add_signal_handler(signum, callback):
        signal_handlers[signum] = callback

    def remove_signal_handler(signum):
        removed_signals.append(signum)
        return True

    monkeypatch.setattr(loop, "add_signal_handler", add_signal_handler, raising=False)
    monkeypatch.setattr(loop, "remove_signal_handler", remove_signal_handler, raising=False)

    class FakeBot:
        def __init__(self):
            self.started = asyncio.Event()
            self.start_cancelled = False
            self.closed = False

        async def start(self, token):
            assert token == "fake-token"
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.start_cancelled = True
                raise

        async def close(self):
            self.closed = True

    bot = FakeBot()
    run_task = asyncio.create_task(run_bot(bot, "fake-token"))
    await bot.started.wait()
    signal_handlers[signal.SIGTERM]()
    await asyncio.wait_for(run_task, timeout=1)

    assert bot.start_cancelled
    assert bot.closed
    assert removed_signals == [signal.SIGTERM]
