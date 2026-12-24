import asyncio
import io
import json
import os
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from commands.audit import AuditCommands
from commands.owner_commands import is_authorized_owner
from components_v2 import send_components_v2
from config import Config, resolve_project_path
from database import Database
from events.guild_events import GuildEvents
from main import SecurityBot
from security.anti_nuke import AntiNuke
from security.owner_lock import OwnerLock
from security.protection_shadows import ProtectionShadows
from security.server_backup import BackupRestoreReport, ServerBackupManager
from security.super_anti_nuke import SuperAntiNuke
from security.state_manager import StateManager
from security.task_queue import DiscordTaskQueue
from security.verification import CaptchaModal, VerificationSystem


async def empty_async_iterator(*args, **kwargs):
    if False:
        yield None


class BotShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_cancels_background_tasks_and_is_idempotent(self):
        bot = SecurityBot()
        task = asyncio.create_task(asyncio.Event().wait())
        bot.background_tasks = [task]
        bot.task_queue = AsyncMock()
        bot.db = AsyncMock()

        await bot.close()
        await bot.close()

        self.assertTrue(task.cancelled())
        bot.task_queue.close.assert_awaited_once()
        bot.db.close.assert_awaited_once()
        self.assertTrue(bot.is_closed())


class PathResolutionTests(unittest.TestCase):
    def test_relative_paths_are_anchored_to_project_root(self):
        project_root = Path(__file__).resolve().parents[1]

        self.assertEqual(resolve_project_path("bot.db"), project_root / "bot.db")
        self.assertEqual(Database("custom.db").db_path, str(project_root / "custom.db"))
        self.assertEqual(Database(":memory:").db_path, ":memory:")

    def test_config_path_and_owner_id_can_be_overridden(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            config_path.write_text(
                json.dumps({"bot": {"owner_id": "123456789012345678"}}),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"ANTI_NUKE_CONFIG": str(config_path)}):
                config = Config()

        self.assertEqual(config.get_owner_id(), 123456789012345678)

    def test_bot_token_uses_environment_variable_before_config_value(self):
        config = Config.__new__(Config)
        config.data = {"bot": {"token": "config-token"}}

        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": " environment-token "}):
            self.assertEqual(config.get_bot_token(), "environment-token")

    def test_invalid_configured_owner_id_is_rejected(self):
        config = Config.__new__(Config)
        config.data = {"bot": {"owner_id": "not-an-id"}}

        with self.assertRaises(ValueError):
            config.get_owner_id()

    def test_role_and_channel_placeholders_are_treated_as_unconfigured(self):
        config = Config.__new__(Config)
        config.data = {
            "roles": {
                "verified": "YOUR_VERIFIED_ROLE_ID",
                "admin": ["YOUR_ADMIN_ROLE_ID"],
            },
            "channels": {
                "security_logs": "YOUR_SECURITY_LOGS_CHANNEL_ID",
            },
        }

        self.assertIsNone(config.get_role("verified"))
        self.assertIsNone(config.get_role("admin"))
        self.assertIsNone(config.get_channel("security_logs"))


class OwnerAuthorizationTests(unittest.TestCase):
    def test_authorization_uses_configured_owner_and_guild_owner(self):
        guild = SimpleNamespace(owner_id=22)

        self.assertTrue(is_authorized_owner(11, 11, guild))
        self.assertTrue(is_authorized_owner(22, 11, guild))
        self.assertFalse(is_authorized_owner(33, 11, guild))


class SuperAntiNukeGuildLookupTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_bypass_uses_the_event_guild(self):
        protection = SuperAntiNuke.__new__(SuperAntiNuke)
        protection.owner_id = None
        protection.bot = SimpleNamespace(user=SimpleNamespace(id=1))
        guild = SimpleNamespace(id=5, owner_id=99)
        owner = SimpleNamespace(id=99)
        thread = SimpleNamespace(guild=guild)
        before_channel = SimpleNamespace(name="before", topic=None, nsfw=False)
        after_channel = SimpleNamespace(
            guild=guild,
            name="after",
            topic=None,
            nsfw=True,
        )
        before_guild = SimpleNamespace(region="us")
        after_guild = SimpleNamespace(owner_id=guild.owner_id, region="eu")

        self.assertTrue(await protection.check_thread_delete(thread, owner))
        self.assertTrue(await protection.check_channel_edit(before_channel, after_channel, owner))
        self.assertTrue(await protection.check_region_change(before_guild, after_guild, owner))
        self.assertTrue(await protection.check_theme_change(before_channel, after_channel, owner))


class DiscordTaskQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_security_queue_runs_before_debounced_recovery(self):
        queue = DiscordTaskQueue(
            recovery_request_interval=0,
            recovery_quiet_period=0.03,
        )
        await queue.start()
        execution_order = []

        async def restore():
            execution_order.append("restore")

        async def contain():
            execution_order.append("contain")

        try:
            recovery_future = await queue.enqueue_recovery(1, ("restore", 1), restore)
            security_future = await queue.enqueue_security(1, ("contain", 1), contain)
            await asyncio.gather(recovery_future, security_future)
        finally:
            await queue.close()

        self.assertEqual(execution_order, ["contain", "restore"])

    async def test_recovery_requests_are_spaced(self):
        queue = DiscordTaskQueue(
            recovery_request_interval=0.04,
            recovery_quiet_period=0,
        )
        await queue.start()
        request_times = []

        async def restore():
            for _ in range(2):
                await queue.before_recovery_request(1)
                request_times.append(asyncio.get_running_loop().time())

        try:
            future = await queue.enqueue_recovery(1, ("paced-restore",), restore)
            await future
        finally:
            await queue.close()

        self.assertGreaterEqual(request_times[1] - request_times[0], 0.035)

    async def test_backup_cancels_pending_shadow_recovery(self):
        queue = DiscordTaskQueue(
            recovery_request_interval=0,
            recovery_quiet_period=0.01,
        )
        await queue.start()
        execution_order = []

        async def restore_shadow():
            execution_order.append("shadow")

        async def restore_backup():
            execution_order.append("backup")

        try:
            shadow_future = await queue.enqueue_recovery(
                1,
                ("channel-shadow", 7),
                restore_shadow,
                priority=queue.SHADOW_PRIORITY,
            )
            await queue.cancel_pending_recovery(
                1,
                lower_priority_than=queue.BACKUP_PRIORITY,
            )
            backup_future = await queue.enqueue_recovery(
                1,
                ("automatic-backup",),
                restore_backup,
                priority=queue.BACKUP_PRIORITY,
            )
            await backup_future
        finally:
            await queue.close()

        self.assertTrue(shadow_future.cancelled())
        self.assertEqual(execution_order, ["backup"])

    async def test_security_containment_strips_roles_and_deletes_webhooks_before_ban(self):
        operation_order = []

        class FakeRole:
            id = 5
            managed = False
            permissions = discord.Permissions(manage_channels=True, manage_webhooks=True)

            def __lt__(self, other):
                return True

        role = FakeRole()
        actor = SimpleNamespace(
            id=123,
            roles=[role],
            remove_roles=AsyncMock(
                side_effect=lambda *args, **kwargs: operation_order.append("roles")
            ),
        )
        webhook = SimpleNamespace(
            id=456,
            user=actor,
            delete=AsyncMock(
                side_effect=lambda **kwargs: operation_order.append("webhook")
            ),
        )
        guild = SimpleNamespace(
            id=1,
            me=SimpleNamespace(top_role=object()),
            get_member=lambda user_id: actor,
            webhooks=AsyncMock(return_value=[webhook]),
            ban=AsyncMock(
                side_effect=lambda *args, **kwargs: operation_order.append("ban")
            ),
        )
        actor.guild = guild
        protection = AntiNuke(
            SimpleNamespace(),
            None,
            SimpleNamespace(get_channel=lambda channel: None),
        )

        await protection._contain_nuke_attempt(actor, guild, "channels_delete", 4)

        self.assertEqual(operation_order, ["roles", "webhook", "ban"])
        actor.remove_roles.assert_awaited_once_with(
            role,
            reason="Anti-Nuke: Экстренное снятие прав при атаке",
            atomic=False,
        )


class StateManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_shadow_restores_reuse_one_created_object(self):
        state_manager = StateManager()
        guild = SimpleNamespace(id=77)
        restored = SimpleNamespace(id=90)
        calls = 0

        async def create_restored_object():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return restored

        results = await asyncio.gather(
            state_manager.restore_object(guild, "channel", 12, create_restored_object),
            state_manager.restore_object(guild, "channel", 12, create_restored_object),
        )

        self.assertEqual(calls, 1)
        self.assertIs(results[0], restored)
        self.assertIs(results[1], restored)

    async def test_deleting_a_restored_object_invalidates_its_reuse_record(self):
        state_manager = StateManager()
        guild = SimpleNamespace(id=77)
        first = SimpleNamespace(id=90)
        second = SimpleNamespace(id=91)
        operations = iter((first, second))
        calls = 0

        async def create_restored_object():
            nonlocal calls
            calls += 1
            return next(operations)

        await state_manager.restore_object(guild, "channel", 12, create_restored_object)
        state_manager.invalidate_restored_object(77, "channel", first.id)
        restored = await state_manager.restore_object(
            guild,
            "channel",
            12,
            create_restored_object,
        )

        self.assertEqual(calls, 2)
        self.assertIs(restored, second)

    async def test_deleted_object_pipeline_skips_shadow_when_snapshot_restore_is_queued(self):
        state_manager = StateManager()
        guild = SimpleNamespace(id=77)
        backup_manager = SimpleNamespace(
            auto_restore_if_needed=AsyncMock(return_value=True)
        )
        restore_shadow = AsyncMock()

        await state_manager.restore_deleted_object(
            guild,
            "channel",
            12,
            backup_manager,
            restore_shadow,
        )

        restore_shadow.assert_not_awaited()


class VerificationCaptchaTests(unittest.IsolatedAsyncioTestCase):
    async def test_answer_is_stored_but_not_shown_or_kept_in_the_view(self):
        verification = VerificationSystem.__new__(VerificationSystem)
        verification.db = SimpleNamespace(
            is_verified=AsyncMock(return_value=False),
            save_captcha=AsyncMock(),
        )
        verification.config = SimpleNamespace(
            get_verification_config=lambda: {"captcha_length": 8, "captcha_timeout": 300},
        )
        verification.generate_captcha = lambda length: ("ABCD2345", b"test-image")
        user = SimpleNamespace(id=123)
        interaction = SimpleNamespace(
            user=user,
            guild=SimpleNamespace(id=456),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        with patch("security.verification.send_components_v2", new_callable=AsyncMock) as send:
            await verification.handle_verification_button(interaction)

        embed = send.call_args.kwargs["embed"]
        view = send.call_args.kwargs["view"]
        self.assertNotIn("ABCD2345", embed.description)
        self.assertFalse(hasattr(view, "captcha_code"))
        verification.db.save_captcha.assert_awaited_once()
        self.assertEqual(verification.db.save_captcha.await_args.args[1], "ABCD2345")

    async def test_generated_captcha_is_rendered_inline_in_v2_media_gallery(self):
        verification = VerificationSystem.__new__(VerificationSystem)
        code, image_data = verification.generate_captcha(8)
        self.assertEqual(len(code), 8)
        self.assertTrue(image_data.startswith(b"\x89PNG\r\n\x1a\n"))

        file = discord.File(io.BytesIO(image_data), filename="verification-captcha.png")
        embed = discord.Embed(description="Введите символы с изображения.")
        embed.set_image(url="attachment://verification-captcha.png")
        sender = AsyncMock()
        await send_components_v2(
            sender,
            embed=embed,
            files=[file],
            ephemeral=True,
        )

        sender.assert_awaited_once()
        self.assertEqual(sender.call_args.kwargs["files"], [file])
        self.assertTrue(sender.call_args.kwargs["ephemeral"])
        view = sender.call_args.kwargs["view"]
        media_gallery = next(
            item
            for item in view.children[0].children
            if isinstance(item, discord.ui.MediaGallery)
        )
        media_component = media_gallery.to_component_dict()["items"][0]["media"]
        self.assertEqual(media_component["url"], "attachment://verification-captcha.png")

    async def test_captcha_modal_uses_v2_text_display_and_labeled_input(self):
        modal = CaptchaModal(None, 123)

        payload = modal.to_dict()

        self.assertEqual(payload["components"][0]["type"], 10)
        self.assertEqual(payload["components"][1]["type"], 18)
        self.assertEqual(payload["components"][1]["component"]["type"], 4)


class AuditPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_audit_entries_are_sent_ephemerally(self):
        user = SimpleNamespace(id=123, name="Moderator")
        entry = SimpleNamespace(
            action=discord.AuditLogAction.channel_create,
            user=user,
            created_at=discord.utils.utcnow(),
            target=None,
            reason=None,
        )

        class FakeGuild:
            def audit_logs(self, *, limit):
                async def iterate():
                    yield entry
                return iterate()

        interaction = SimpleNamespace(
            user=user,
            guild=FakeGuild(),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        command = AuditCommands(None, None)
        command.check_permissions = AsyncMock(return_value=True)

        with patch("commands.audit.send_components_v2", new_callable=AsyncMock) as send:
            await AuditCommands.audit.callback(command, interaction)

        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        send.assert_awaited_once()
        self.assertTrue(send.call_args.kwargs["ephemeral"])


class DatabaseCounterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database(":memory:")
        await self.db.connect()

    async def asyncTearDown(self):
        await self.db.close()

    async def test_expired_spam_window_starts_at_one(self):
        self.assertEqual(await self.db.track_message(1, 2, 60), 1)
        await self.db.conn.execute(
            "UPDATE spam_tracking SET first_message_time = ? WHERE user_id = ? AND guild_id = ?",
            (time.time() - 61, 1, 2),
        )
        await self.db.conn.commit()

        self.assertEqual(await self.db.track_message(1, 2, 60), 1)
        self.assertEqual(await self.db.get_spam_count(1, 2, 60), 1)

    async def test_expired_nuke_window_starts_at_one(self):
        self.assertEqual(await self.db.track_nuke_action(1, 2, "bans", 60), 1)
        await self.db.conn.execute(
            "UPDATE nuke_tracking SET first_action_time = ? "
            "WHERE user_id = ? AND guild_id = ? AND action_type = ?",
            (time.time() - 61, 1, 2, "bans"),
        )
        await self.db.conn.commit()

        self.assertEqual(await self.db.track_nuke_action(1, 2, "bans", 60), 1)
        self.assertEqual(await self.db.get_nuke_count(1, 2, "bans", 60), 1)

    async def test_expired_rows_are_removed_when_read(self):
        await self.db.track_message(3, 4, 60)
        await self.db.track_nuke_action(3, 4, "kicks", 60)
        expired_at = time.time() - 61
        await self.db.conn.execute(
            "UPDATE spam_tracking SET first_message_time = ? WHERE user_id = ? AND guild_id = ?",
            (expired_at, 3, 4),
        )
        await self.db.conn.execute(
            "UPDATE nuke_tracking SET first_action_time = ? "
            "WHERE user_id = ? AND guild_id = ? AND action_type = ?",
            (expired_at, 3, 4, "kicks"),
        )
        await self.db.conn.commit()

        self.assertEqual(await self.db.get_spam_count(3, 4, 60), 0)
        self.assertEqual(await self.db.get_nuke_count(3, 4, "kicks", 60), 0)
        self.assertEqual(await self.db.track_message(3, 4, 60), 1)
        self.assertEqual(await self.db.track_nuke_action(3, 4, "kicks", 60), 1)

    async def test_protection_shadows_survive_manager_recreation(self):
        shadow_data = {"name": "safe-channel", "created_at": time.time()}
        first_manager = ProtectionShadows(None, self.db, None)
        await first_manager.save_shadow_to_db(44, "channel", 55, shadow_data)

        second_manager = ProtectionShadows(None, self.db, None)
        loaded = await second_manager.load_shadow_from_db(44, "channel", 55)

        self.assertEqual(loaded, shadow_data)

    async def test_protection_shadow_rejects_unknown_item_type(self):
        with self.assertRaises(ValueError):
            await self.db.save_protection_shadow(44, "webhook", 55, {"name": "x"})

    async def test_category_shadow_restores_after_manager_recreation(self):
        shadow_data = {"name": "safe-category", "position": 3, "permissions": {}}
        await self.db.save_protection_shadow(44, "category", 55, shadow_data)
        manager = ProtectionShadows(None, self.db, None)
        category = object()
        create_category = AsyncMock(return_value=category)
        guild = SimpleNamespace(
            id=44,
            get_member=lambda target_id: None,
            get_role=lambda target_id: None,
            create_category=create_category,
        )

        restored = await manager.restore_category(guild, 55)

        self.assertIs(restored, category)
        create_category.assert_awaited_once_with(
            name="safe-category",
            overwrites={},
            position=3,
            reason="Protection Shadows: Автовосстановление",
        )

    async def test_shadow_restore_surfaces_discord_api_errors(self):
        await self.db.save_protection_shadow(44, "channel", 55, {"name": "safe-channel"})
        manager = ProtectionShadows(None, self.db, None)
        guild = SimpleNamespace(
            id=44,
            create_text_channel=AsyncMock(side_effect=RuntimeError("API unavailable")),
        )

        with self.assertRaisesRegex(RuntimeError, "API unavailable"):
            await manager.restore_channel(guild, 55)

    async def test_concurrent_spam_increments_return_atomic_counts(self):
        counts = await asyncio.gather(
            *(self.db.track_message(10, 20, 60) for _ in range(20))
        )

        self.assertEqual(sorted(counts), list(range(1, 21)))
        self.assertEqual(await self.db.get_spam_count(10, 20, 60), 20)

    async def test_concurrent_nuke_increments_return_atomic_counts(self):
        counts = await asyncio.gather(
            *(self.db.track_nuke_action(10, 20, "bans", 60) for _ in range(20))
        )

        self.assertEqual(sorted(counts), list(range(1, 21)))
        self.assertEqual(await self.db.get_nuke_count(10, 20, "bans", 60), 20)

    async def test_file_database_uses_wal_and_autocommit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "database.db")
            await db.connect()
            try:
                async with db.conn.execute("PRAGMA journal_mode") as cursor:
                    journal_mode = await cursor.fetchone()
                async with db.conn.execute("PRAGMA busy_timeout") as cursor:
                    busy_timeout = await cursor.fetchone()
                async with db.conn.execute("PRAGMA synchronous") as cursor:
                    synchronous = await cursor.fetchone()

                self.assertEqual(journal_mode[0].lower(), "wal")
                self.assertEqual(busy_timeout[0], 30000)
                self.assertEqual(synchronous[0], 1)
                self.assertIsNone(db.conn.isolation_level)
            finally:
                await db.close()

    async def test_concurrent_counters_across_connections_remain_atomic(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "database.db"
            first_db = Database(db_path)
            second_db = Database(db_path)
            await first_db.connect()
            await second_db.connect()
            try:
                counts = await asyncio.gather(
                    *(
                        database.track_message(10, 20, 60)
                        for database in (first_db, second_db)
                        for _ in range(100)
                    )
                )
                self.assertEqual(sorted(counts), list(range(1, 201)))
            finally:
                await first_db.close()
                await second_db.close()


class OwnerLockPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database(":memory:")
        await self.db.connect()
        self.role = SimpleNamespace(
            id=77,
            name="Moderators",
            permissions=discord.Permissions(administrator=True, manage_roles=True, view_channel=True),
        )

        async def edit_role(*, permissions, reason):
            self.role.permissions = permissions

        self.role.edit = AsyncMock(side_effect=edit_role)
        self.roles = {self.role.id: self.role}
        member = SimpleNamespace(
            id=88,
            guild_permissions=SimpleNamespace(administrator=True),
            roles=[self.role],
        )
        self.guild = SimpleNamespace(
            id=44,
            owner_id=99,
            name="Guild",
            members=[member],
            get_role=lambda role_id: self.roles.get(role_id),
            get_channel=lambda channel_id: None,
        )
        self.config = SimpleNamespace(
            get_owner_id=lambda: 99,
            get=lambda *keys, default=None: [str(self.role.id)] if keys == ("roles", "admin") else default,
            get_channel=lambda name: None,
        )

    async def asyncTearDown(self):
        await self.db.close()

    async def test_restore_survives_owner_lock_recreation(self):
        original_permissions = self.role.permissions.value
        first_lock = OwnerLock(None, self.db, self.config)

        enabled = await first_lock.enable_owner_lock(self.guild)

        self.assertTrue(enabled.success)
        self.assertFalse(self.role.permissions.administrator)
        self.assertFalse(self.role.permissions.manage_roles)

        restarted_lock = OwnerLock(None, self.db, self.config)
        self.assertTrue(await restarted_lock.is_locked(self.guild.id))
        restored = await restarted_lock.disable_owner_lock(self.guild)

        self.assertTrue(restored.success)
        self.assertFalse(restored.enabled)
        self.assertEqual(self.role.permissions.value, original_permissions)
        self.assertIsNone(await self.db.get_owner_lock_snapshot(self.guild.id))

    async def test_failed_restore_keeps_snapshot_and_locked_state(self):
        owner_lock = OwnerLock(None, self.db, self.config)
        await owner_lock.enable_owner_lock(self.guild)
        self.roles.clear()

        result = await owner_lock.disable_owner_lock(self.guild)

        self.assertFalse(result.success)
        self.assertTrue(result.enabled)
        self.assertTrue(owner_lock.locked_guilds[self.guild.id])
        self.assertIsNotNone(await self.db.get_owner_lock_snapshot(self.guild.id))


class GuildAuditMatchingTests(unittest.IsolatedAsyncioTestCase):
    async def test_requires_recent_matching_target_and_non_bot_actor(self):
        now = discord.utils.utcnow()
        actor = SimpleNamespace(id=101)
        entries = [
            SimpleNamespace(
                action=discord.AuditLogAction.channel_delete,
                created_at=now - timedelta(seconds=31),
                target=SimpleNamespace(id=5),
                user=actor,
            ),
            SimpleNamespace(
                action=discord.AuditLogAction.channel_delete,
                created_at=now,
                target=SimpleNamespace(id=6),
                user=actor,
            ),
            SimpleNamespace(
                action=discord.AuditLogAction.channel_delete,
                created_at=now,
                target=SimpleNamespace(id=5),
                user=SimpleNamespace(id=999),
            ),
            SimpleNamespace(
                action=discord.AuditLogAction.channel_delete,
                created_at=now,
                target=SimpleNamespace(id=5),
                user=actor,
            ),
        ]

        class FakeGuild:
            id = 1

            def audit_logs(self, *, limit, after):
                async def iterate():
                    for entry in entries:
                        if entry.created_at >= after:
                            yield entry
                return iterate()

        events = GuildEvents(
            SimpleNamespace(user=SimpleNamespace(id=999)),
            None,
            None,
            None,
            None,
            None,
        )
        found = await events.find_recent_audit_entry(
            FakeGuild(),
            discord.AuditLogAction.channel_delete,
            5,
        )

        self.assertIs(found, entries[-1])

    async def test_audit_page_cache_serves_multiple_exact_targets(self):
        now = discord.utils.utcnow()
        actor = SimpleNamespace(id=101)
        entries = [
            SimpleNamespace(
                id=1,
                action=discord.AuditLogAction.channel_delete,
                created_at=now,
                target=SimpleNamespace(id=5),
                user=actor,
            ),
            SimpleNamespace(
                id=2,
                action=discord.AuditLogAction.channel_delete,
                created_at=now,
                target=SimpleNamespace(id=6),
                user=actor,
            ),
        ]

        class FakeGuild:
            id = 1
            audit_log_requests = 0

            def audit_logs(self, *, limit, after):
                self.audit_log_requests += 1

                async def iterate():
                    for entry in entries:
                        if entry.created_at >= after:
                            yield entry
                return iterate()

        guild = FakeGuild()
        events = GuildEvents(
            SimpleNamespace(user=SimpleNamespace(id=999)),
            None,
            None,
            None,
            None,
            None,
        )

        first = await events.find_recent_audit_entry(
            guild,
            discord.AuditLogAction.channel_delete,
            5,
        )
        second = await events.find_recent_audit_entry(
            guild,
            discord.AuditLogAction.channel_delete,
            6,
        )

        self.assertIs(first, entries[0])
        self.assertIs(second, entries[1])
        self.assertEqual(guild.audit_log_requests, 1)
        self.assertTrue(events.claim_audit_entry(guild.id, first))
        self.assertFalse(events.claim_audit_entry(guild.id, first))

    async def test_confirmed_audit_action_is_counted_once(self):
        user = SimpleNamespace(id=101)
        guild = SimpleNamespace(
            id=77,
            me=SimpleNamespace(
                guild_permissions=SimpleNamespace(view_audit_log=True),
            ),
        )
        entry = SimpleNamespace(id=555, user=user)
        events = GuildEvents(
            SimpleNamespace(user=SimpleNamespace(id=999)),
            None,
            SimpleNamespace(is_enabled=lambda *keys: True),
            SimpleNamespace(check_action=AsyncMock(return_value=True)),
            None,
            None,
        )
        events.find_recent_audit_entry = AsyncMock(return_value=entry)

        await events.check_audit_action(
            guild,
            discord.AuditLogAction.role_delete,
            55,
            "roles_delete",
        )
        await events.check_audit_action(
            guild,
            discord.AuditLogAction.role_delete,
            55,
            "roles_delete",
        )

        events.anti_nuke.check_action.assert_awaited_once_with(
            user,
            "roles_delete",
            guild,
        )


class AntiNukeRiskScoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_actions_score_trusted_admin_without_banning(self):
        config_data = {
            "risk_window": 60,
            "risk_threshold": 10,
            "time_window": 60,
            "max_channels_delete": 100,
            "max_bans": 100,
            "risk_points": {
                "channels_delete": 5,
                "bans": 3,
            },
            "whitelist": [22],
        }
        config = SimpleNamespace(
            is_enabled=lambda *keys: True,
            get_security_config=lambda name: config_data,
        )
        db = SimpleNamespace(
            track_nuke_action=AsyncMock(return_value=1),
            track_nuke_risk=AsyncMock(side_effect=[5, 8, 11]),
        )
        bot = SimpleNamespace(
            user=SimpleNamespace(id=1),
            is_protection_enabled=lambda guild_id: True,
        )
        anti_nuke = AntiNuke(bot, db, config)
        anti_nuke.handle_nuke_attempt = AsyncMock()
        admin = SimpleNamespace(
            id=22,
            guild_permissions=SimpleNamespace(administrator=True),
        )
        guild = SimpleNamespace(id=77, owner_id=99)

        self.assertTrue(await anti_nuke.check_action(admin, "channels_delete", guild))
        self.assertTrue(await anti_nuke.check_action(admin, "bans", guild))
        self.assertFalse(await anti_nuke.check_action(admin, "bans", guild))

        anti_nuke.handle_nuke_attempt.assert_awaited_once()
        call = anti_nuke.handle_nuke_attempt.await_args
        self.assertEqual(call.args[4], 11)
        self.assertFalse(call.kwargs["ban_user"])

    async def test_risk_score_expires_outside_its_sliding_window(self):
        db = Database(":memory:")
        await db.connect()
        anti_nuke = AntiNuke(None, db, None)
        try:
            first_score = await anti_nuke.track_risk_action(22, 77, 5, 0.01)
            await asyncio.sleep(0.02)
            next_score = await anti_nuke.track_risk_action(22, 77, 3, 0.01)
        finally:
            await db.close()

        self.assertEqual(first_score, 5)
        self.assertEqual(next_score, 3)

    async def test_concurrent_risk_events_are_summed_atomically(self):
        db = Database(":memory:")
        await db.connect()
        try:
            scores = await asyncio.gather(
                *(db.track_nuke_risk(22, 77, 1, 60) for _ in range(20))
            )
        finally:
            await db.close()

        self.assertEqual(sorted(scores), list(range(1, 21)))

    async def test_risk_events_survive_database_reconnection(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "risk.db"
            first_db = Database(db_path)
            await first_db.connect()
            await first_db.track_nuke_risk(22, 77, 5, 60)
            await first_db.close()

            second_db = Database(db_path)
            await second_db.connect()
            try:
                score = await second_db.track_nuke_risk(22, 77, 3, 60)
            finally:
                await second_db.close()

        self.assertEqual(score, 8)


class BackupRestoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database(":memory:")
        await self.db.connect()
        self.manager = ServerBackupManager(None, self.db, None)

    async def asyncTearDown(self):
        await self.db.close()

    async def test_backup_id_selects_exact_backup_for_its_guild(self):
        backup_data = {"guild_id": 77, "guild_name": "Selected"}
        first_id = 1700000000.123456
        second_id = 1700000001.654321
        await self.db.conn.executemany(
            "INSERT INTO server_backups (guild_id, backup_data, created_at) VALUES (?, ?, ?)",
            [
                (77, json.dumps(backup_data), first_id),
                (77, json.dumps({"guild_id": 77, "guild_name": "Other"}), second_id),
            ],
        )
        await self.db.conn.commit()

        selected = await self.manager.get_backup(77, f"{first_id:.6f}")
        wrong_guild = await self.manager.get_backup(78, f"{first_id:.6f}")

        self.assertEqual(selected, backup_data)
        self.assertIsNone(wrong_guild)

    async def test_created_backup_returns_id_accepted_by_restore_lookup(self):
        guild = SimpleNamespace(
            id=77,
            name="Backup test",
            icon=None,
            banner=None,
            splash=None,
            discovery_splash=None,
            roles=[],
            categories=[],
            channels=[],
            threads=[],
        )

        backup_id = await self.manager.create_backup(guild)
        restored_data = await self.manager.get_backup(guild.id, backup_id)

        self.assertRegex(backup_id, r"^[0-9]{1,20}\.[0-9]{6}$")
        self.assertEqual(restored_data["guild_name"], guild.name)

    async def test_unknown_backup_id_does_not_fall_back_to_latest(self):
        self.manager.get_latest_backup = AsyncMock(side_effect=AssertionError)
        guild = SimpleNamespace(id=77)

        report = await self.manager.restore_from_backup(guild, "1700000000.123456")

        self.assertFalse(report.backup_found)
        self.assertFalse(report.failed_operations)
        self.manager.get_latest_backup.assert_not_awaited()

    async def test_partial_restore_is_not_reported_as_success(self):
        self.manager.get_latest_backup = AsyncMock(return_value={
            "guild_id": 77,
            "guild_name": "New name",
            "roles": [{
                "id": 12,
                "name": "Missing",
                "color": 0,
                "hoist": False,
                "mentionable": False,
                "permissions": 0,
            }],
            "categories": [],
            "channels": [],
            "threads": [],
        })
        guild = SimpleNamespace(
            id=77,
            roles=[],
            categories=[],
            channels=[],
            threads=[],
            name="New name",
            create_role=AsyncMock(side_effect=RuntimeError("API unavailable")),
            edit=AsyncMock(),
            get_thread=lambda thread_id: None,
        )

        report = await self.manager.restore_from_backup(guild)

        self.assertTrue(report.backup_found)
        self.assertEqual(report.completed_operations, 0)
        self.assertEqual(report.failed_operations, ["роль «Missing»"])
        guild.edit.assert_not_awaited()
        self.assertFalse(report.success)

    async def test_restore_removes_objects_absent_from_backup(self):
        everyone = SimpleNamespace(id=77, name="@everyone", managed=False)
        extra_role = SimpleNamespace(
            id=88,
            name="Extra role",
            managed=False,
            delete=AsyncMock(return_value=None),
        )
        extra_category = SimpleNamespace(
            id=89,
            name="Extra category",
            delete=AsyncMock(return_value=None),
        )
        extra_channel = MagicMock(spec=discord.TextChannel)
        extra_channel.id = 90
        extra_channel.name = "extra-channel"
        extra_channel.delete = AsyncMock(return_value=None)
        guild = SimpleNamespace(
            id=77,
            name="Snapshot",
            roles=[everyone, extra_role],
            categories=[extra_category],
            channels=[extra_channel],
            threads=[],
            get_thread=lambda thread_id: None,
        )
        self.manager.get_latest_backup = AsyncMock(return_value={
            "guild_id": 77,
            "guild_name": "Snapshot",
            "roles": [],
            "categories": [],
            "channels": [],
            "threads": [],
        })

        report = await self.manager.restore_from_backup(guild)

        self.assertTrue(report.success, report.failed_operations)
        extra_role.delete.assert_awaited_once()
        extra_category.delete.assert_awaited_once()
        extra_channel.delete.assert_awaited_once()

    async def test_restore_overwrites_exactly_and_removes_extra_permissions(self):
        expected_role = MagicMock(spec=discord.Role)
        expected_role.id = 88
        extra_member = MagicMock(spec=discord.Member)
        extra_member.id = 99
        existing_overwrites = {
            expected_role: discord.PermissionOverwrite(view_channel=False),
            extra_member: discord.PermissionOverwrite(send_messages=True),
        }
        target_obj = SimpleNamespace(
            overwrites=existing_overwrites,
            set_permissions=AsyncMock(return_value=None),
        )
        guild = SimpleNamespace(
            get_member=lambda member_id: (
                extra_member if member_id == extra_member.id else None
            ),
            get_role=lambda role_id: (
                expected_role if role_id == expected_role.id else None
            ),
        )
        expected_overwrite = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=False,
        )
        permissions = expected_overwrite.pair()
        report = BackupRestoreReport(backup_found=True)

        await self.manager._restore_overwrites_exact(
            guild,
            {expected_role.id: expected_role},
            target_obj,
            {
                str(expected_role.id): {
                    "allow": permissions[0].value,
                    "deny": permissions[1].value,
                },
            },
            "тестового канала",
            report,
        )

        self.assertTrue(report.success, report.failed_operations)
        self.assertEqual(target_obj.set_permissions.await_count, 2)
        calls_by_target = {
            call.args[0].id: call.kwargs["overwrite"]
            for call in target_obj.set_permissions.await_args_list
        }
        self.assertEqual(calls_by_target[expected_role.id], expected_overwrite)
        self.assertIsNone(calls_by_target[extra_member.id])

    async def test_restore_updates_existing_objects_without_duplicating_them(self):
        role = SimpleNamespace(
            id=11,
            name="Moderator",
            color=discord.Color.blue(),
            hoist=True,
            mentionable=True,
            permissions=discord.Permissions(1),
            position=3,
            managed=False,
            edit=AsyncMock(return_value=None),
        )
        category = SimpleNamespace(
            id=21,
            name="General",
            position=2,
            overwrites={},
            edit=AsyncMock(return_value=None),
            set_permissions=AsyncMock(),
        )
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 31
        channel.name = "chat"
        channel.category_id = category.id
        channel.category = category
        channel.position = 3
        channel.overwrites = {}
        channel.is_news.return_value = False
        channel.edit = AsyncMock(return_value=None)
        channel.set_permissions = AsyncMock()
        channel.archived_threads = empty_async_iterator

        self.manager.get_latest_backup = AsyncMock(return_value={
            "guild_id": 77,
            "guild_name": "Snapshot server",
            "guild_icon": None,
            "roles": [{
                "id": role.id,
                "name": role.name,
                "color": 0,
                "hoist": False,
                "mentionable": False,
                "permissions": 0,
                "position": role.position,
            }],
            "categories": [{
                "id": category.id,
                "name": category.name,
                "position": 1,
                "permissions": {},
            }],
            "channels": [{
                "id": channel.id,
                "name": channel.name,
                "type": "text",
                "category_id": category.id,
                "position": 1,
                "topic": None,
                "nsfw": False,
                "slowmode_delay": 0,
                "default_auto_archive_duration": 1440,
                "default_thread_slowmode_delay": 0,
                "permissions": {},
            }],
            "threads": [],
        })
        guild = SimpleNamespace(
            id=77,
            roles=[role],
            categories=[category],
            channels=[channel],
            threads=[],
            name="Current server",
            edit=AsyncMock(return_value=None),
            create_role=AsyncMock(side_effect=AssertionError("existing role must not be duplicated")),
            create_category=AsyncMock(side_effect=AssertionError("existing category must not be duplicated")),
            create_text_channel=AsyncMock(side_effect=AssertionError("existing channel must not be duplicated")),
            get_thread=lambda thread_id: None,
        )

        report = await self.manager.restore_from_backup(guild)

        self.assertTrue(report.success)
        guild.edit.assert_awaited_once()
        self.assertEqual(guild.edit.await_args.kwargs["name"], "Snapshot server")
        guild.create_role.assert_not_awaited()
        guild.create_category.assert_not_awaited()
        guild.create_text_channel.assert_not_awaited()
        role.edit.assert_awaited_once()
        category.edit.assert_awaited_once()
        channel.edit.assert_awaited_once()
        self.assertEqual(role.edit.await_args.kwargs["color"].value, 0)
        self.assertFalse(role.edit.await_args.kwargs["hoist"])
        self.assertFalse(role.edit.await_args.kwargs["mentionable"])
        self.assertEqual(role.edit.await_args.kwargs["permissions"].value, 0)
        self.assertEqual(category.edit.await_args.kwargs["position"], 1)
        self.assertEqual(channel.edit.await_args.kwargs["position"], 1)
        self.assertIs(channel.edit.await_args.kwargs["category"], category)
        self.assertFalse(channel.edit.await_args.kwargs["nsfw"])
        self.assertEqual(channel.edit.await_args.kwargs["slowmode_delay"], 0)

    async def test_restore_matches_existing_objects_by_name_and_type(self):
        role = SimpleNamespace(
            id=110,
            name="Moderator",
            color=discord.Color(0),
            hoist=False,
            mentionable=False,
            permissions=discord.Permissions(0),
            position=1,
            managed=False,
            edit=AsyncMock(return_value=None),
        )
        category = SimpleNamespace(
            id=210,
            name="General",
            position=1,
            overwrites={},
            edit=AsyncMock(return_value=None),
            set_permissions=AsyncMock(),
        )
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 310
        channel.name = "chat"
        channel.category_id = category.id
        channel.category = category
        channel.position = 1
        channel.overwrites = {}
        channel.is_news.return_value = False
        channel.edit = AsyncMock(return_value=None)
        channel.set_permissions = AsyncMock()
        channel.archived_threads = empty_async_iterator
        channel.create_thread = AsyncMock(
            side_effect=AssertionError("matching thread must not be duplicated")
        )
        thread = SimpleNamespace(
            id=410,
            name="old-thread",
            parent_id=channel.id,
            type=discord.ChannelType.public_thread,
            edit=AsyncMock(return_value=None),
        )

        self.manager.get_latest_backup = AsyncMock(return_value={
            "guild_id": 77,
            "guild_name": "Old server name",
            "roles": [{
                "id": 11,
                "name": role.name,
                "color": 0,
                "hoist": False,
                "mentionable": False,
                "permissions": 0,
                "position": 1,
            }],
            "categories": [{
                "id": 21,
                "name": category.name,
                "position": 1,
                "permissions": {},
            }],
            "channels": [{
                "id": 31,
                "name": channel.name,
                "type": "text",
                "category_id": 21,
                "position": 1,
                "topic": None,
                "nsfw": False,
                "slowmode_delay": 0,
                "default_auto_archive_duration": 1440,
                "default_thread_slowmode_delay": 0,
                "permissions": {},
            }],
            "threads": [{
                "id": 41,
                "name": thread.name,
                "parent_id": 31,
                "type": str(thread.type),
                "archived": False,
                "locked": False,
            }],
        })
        guild = SimpleNamespace(
            id=77,
            roles=[role],
            categories=[category],
            channels=[channel],
            threads=[thread],
            name="Old server name",
            edit=AsyncMock(),
            create_role=AsyncMock(side_effect=AssertionError("matching role must not be duplicated")),
            create_category=AsyncMock(side_effect=AssertionError("matching category must not be duplicated")),
            create_text_channel=AsyncMock(side_effect=AssertionError("matching channel must not be duplicated")),
            get_thread=lambda thread_id: None,
        )

        report = await self.manager.restore_from_backup(guild)

        self.assertTrue(report.success)
        guild.create_role.assert_not_awaited()
        guild.create_category.assert_not_awaited()
        guild.create_text_channel.assert_not_awaited()
        role.edit.assert_awaited_once()
        category.edit.assert_awaited_once()
        channel.edit.assert_awaited_once()
        channel.create_thread.assert_not_awaited()
        thread.edit.assert_awaited_once()
        self.assertEqual(thread.edit.await_args.kwargs["name"], "old-thread")
        self.assertFalse(thread.edit.await_args.kwargs["archived"])
        self.assertFalse(thread.edit.await_args.kwargs["locked"])

    async def test_restore_creates_only_missing_roles_categories_and_channel_types(self):
        created_role = SimpleNamespace(id=110, name="Moderator")
        created_category = SimpleNamespace(id=210, name="General")
        created_voice = SimpleNamespace(id=310, name="voice")
        created_forum = SimpleNamespace(id=311, name="forum")
        self.manager.get_latest_backup = AsyncMock(return_value={
            "guild_id": 77,
            "guild_name": "Snapshot name",
            "roles": [{
                "id": 11,
                "name": "Moderator",
                "color": 0,
                "hoist": False,
                "mentionable": False,
                "permissions": 0,
            }],
            "categories": [{
                "id": 21,
                "name": "General",
                "permissions": {},
            }],
            "channels": [
                {
                    "id": 31,
                    "name": "voice",
                    "type": "voice",
                    "category_id": 21,
                    "permissions": {},
                },
                {
                    "id": 32,
                    "name": "forum",
                    "type": "forum",
                    "category_id": 21,
                    "media": False,
                    "available_tags": [],
                    "permissions": {},
                },
            ],
            "threads": [],
        })
        guild = SimpleNamespace(
            id=77,
            roles=[],
            categories=[],
            channels=[],
            threads=[],
            name="Snapshot name",
            create_role=AsyncMock(return_value=created_role),
            create_category=AsyncMock(return_value=created_category),
            create_text_channel=AsyncMock(side_effect=AssertionError("unexpected text channel")),
            create_voice_channel=AsyncMock(return_value=created_voice),
            create_stage_channel=AsyncMock(side_effect=AssertionError("unexpected stage channel")),
            create_forum=AsyncMock(return_value=created_forum),
            edit=AsyncMock(return_value=None),
            get_thread=lambda thread_id: None,
        )

        report = await self.manager.restore_from_backup(guild)

        self.assertTrue(report.success)
        guild.create_role.assert_awaited_once()
        guild.create_category.assert_awaited_once()
        guild.create_voice_channel.assert_awaited_once()
        guild.create_forum.assert_awaited_once()
        self.assertEqual(report.completed_operations, 4)
        guild.edit.assert_not_awaited()

    async def test_snapshot_restore_reuses_role_created_by_shadow_restore(self):
        role = SimpleNamespace(
            id=90,
            position=1,
            edit=AsyncMock(return_value=None),
        )
        self.manager.state_manager.remember_restored_object(77, "role", 55, role)
        backup_data = {
            "guild_id": 77,
            "guild_name": "Guild",
            "roles": [{
                "id": 55,
                "name": "Moderator",
                "color": 0,
                "hoist": False,
                "mentionable": False,
                "position": 1,
                "permissions": 0,
            }],
            "categories": [],
            "channels": [],
            "threads": [],
        }
        self.manager.get_latest_backup = AsyncMock(return_value=backup_data)
        guild = SimpleNamespace(
            id=77,
            roles=[],
            categories=[],
            channels=[],
            get_role=lambda role_id: role if role_id == role.id else None,
            get_thread=lambda thread_id: None,
            edit=AsyncMock(return_value=None),
            create_role=AsyncMock(side_effect=AssertionError("duplicate role creation")),
        )

        report = await self.manager.restore_from_backup(guild)

        self.assertTrue(report.success)
        guild.create_role.assert_not_awaited()
        role.edit.assert_awaited_once()

    async def test_asset_download_rejects_non_discord_destinations(self):
        with self.assertRaises(ValueError):
            await self.manager.download_asset("http://127.0.0.1/private")


if __name__ == "__main__":
    unittest.main()
