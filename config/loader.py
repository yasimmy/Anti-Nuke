import os
import json
from pathlib import Path
from typing import Dict, Any, Optional, Union


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def resolve_project_path(path: Union[str, os.PathLike]) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    return candidate.resolve()

class Config:
    def __init__(self, config_path: Optional[Union[str, os.PathLike]] = None):
        configured_path = config_path
        if configured_path is None:
            configured_path = os.environ.get("ANTI_NUKE_CONFIG") or "config.json"
        self.config_path = resolve_project_path(configured_path)
        self.data: Dict[str, Any] = {}
        self.load()

    def load(self):
        """Загрузка конфигурации из файла"""
        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError as error:
            raise FileNotFoundError(f"Конфигурационный файл {self.config_path} не найден.") from error
        except PermissionError as error:
            raise PermissionError(f"Нет доступа к конфигурационному файлу {self.config_path}.") from error
        except json.JSONDecodeError as error:
            raise ValueError(f"Ошибка при чтении {self.config_path}. Проверьте формат JSON.") from error
        if not isinstance(data, dict):
            raise ValueError(f"Корень конфигурационного файла {self.config_path} должен быть JSON-объектом.")
        self.data = data

    def get(self, *keys, default=None):
        """Получение значения по ключам (поддержка вложенных ключей)"""
        value = self.data
        for key in keys:
            if isinstance(value, dict):
                value = value.get(key)
                if value is None:
                    return default
            else:
                return default
        return value if value is not None else default

    def get_bot_token(self) -> str:
        """Получение токена бота"""
        token = os.environ.get("DISCORD_BOT_TOKEN")
        if token and token.strip():
            return token.strip()
        return str(self.get("bot", "token") or "").strip()

    def get_owner_id(self) -> Optional[int]:
        owner_id = self.get("bot", "owner_id")
        if owner_id in (None, "", "YOUR_OWNER_USER_ID"):
            return None
        if isinstance(owner_id, bool):
            raise ValueError("bot.owner_id должен быть положительным целым Discord ID.")
        try:
            owner_id = int(owner_id)
        except (TypeError, ValueError) as error:
            raise ValueError("bot.owner_id должен быть положительным целым Discord ID.") from error
        if owner_id <= 0 or owner_id >= 2**64:
            raise ValueError("bot.owner_id должен быть положительным целым Discord ID.")
        return owner_id

    def get_prefix(self) -> str:
        """Получение префикса"""
        return self.get("bot", "prefix") or "!"

    def get_role(self, role_name: str) -> Optional[str]:
        """Получение ID роли"""
        role_data = self.get("roles", role_name)
        role_ids = role_data if isinstance(role_data, list) else [role_data]
        for role_id in role_ids:
            configured_id = self._normalize_discord_id(role_id)
            if configured_id is not None:
                return configured_id
        return None

    def get_channel(self, channel_name: str) -> Optional[str]:
        """Получение ID канала"""
        return self._normalize_discord_id(self.get("channels", channel_name))

    @staticmethod
    def _normalize_discord_id(value) -> Optional[str]:
        if value is None or isinstance(value, bool):
            return None
        normalized = str(value).strip()
        if not normalized.isdecimal():
            return None
        discord_id = int(normalized)
        if discord_id <= 0 or discord_id >= 2**64:
            return None
        return normalized

    def is_enabled(self, *keys) -> bool:
        """Проверка включен ли модуль"""
        return self.get(*keys, "enabled", default=False)

    def get_security_config(self, module: str) -> Dict[str, Any]:
        """Получение конфигурации модуля безопасности"""
        return self.get("security", module, default={})

    def get_moderation_config(self, module: str) -> Dict[str, Any]:
        """Получение конфигурации модуля модерации"""
        return self.get("moderation", module, default={})

    def get_verification_config(self) -> Dict[str, Any]:
        """Получение конфигурации верификации"""
        return self.get("verification", default={})
