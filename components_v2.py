import copy
from datetime import timezone
from typing import Any, Awaitable, Callable, Optional, Sequence, TypeVar

import discord


_T = TypeVar("_T")


def _split_text(text: str, limit: int = 3900) -> list[str]:
    chunks = []
    while len(text) > limit:
        split_at = text.rfind("\n", 0, limit + 1)
        if split_at <= 0:
            split_at = limit
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


def create_components_v2_view(
    embed: discord.Embed,
    view: Optional[discord.ui.View] = None,
    file_components: Optional[Sequence[discord.File]] = None,
) -> discord.ui.LayoutView:
    layout = discord.ui.LayoutView(timeout=view.timeout if view else 180)
    container = discord.ui.Container()

    author_name = embed.author.name
    header_parts = []
    if author_name:
        header_parts.append(f"-# {author_name}")
    if embed.title:
        header_parts.append(f"## {embed.title}")

    thumbnail_url = embed.thumbnail.url
    if header_parts:
        header = discord.ui.TextDisplay("\n".join(header_parts))
        if thumbnail_url:
            container.add_item(
                discord.ui.Section(
                    header,
                    accessory=discord.ui.Thumbnail(thumbnail_url),
                )
            )
        else:
            container.add_item(header)

    body_parts = []
    if embed.description:
        body_parts.append(embed.description)
    for field in embed.fields:
        if field.inline:
            body_parts.append(f"**{field.name}** · {field.value}")
        else:
            body_parts.append(f"**{field.name}**\n{field.value}")

    body_text = "\n\n".join(body_parts)
    if body_text:
        if header_parts:
            container.add_item(discord.ui.Separator())
        for chunk in _split_text(body_text):
            container.add_item(discord.ui.TextDisplay(chunk))

    for file in file_components or ():
        container.add_item(discord.ui.File(file))

    image_url = embed.image.url
    if image_url:
        if header_parts or body_text:
            container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.MediaGallery(
                discord.MediaGalleryItem(image_url)
            )
        )
    elif thumbnail_url and not header_parts:
        container.add_item(
            discord.ui.MediaGallery(
                discord.MediaGalleryItem(thumbnail_url)
            )
        )

    footer_parts = []
    if embed.footer.text:
        footer_parts.append(embed.footer.text)
    if embed.timestamp:
        timestamp = embed.timestamp
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        footer_parts.append(f"<t:{int(timestamp.timestamp())}:F>")
    if footer_parts:
        if header_parts or body_text or image_url or thumbnail_url:
            container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {' · '.join(footer_parts)}"))

    if view:
        grouped_items = {}
        group_order = []
        for item in view.children:
            row = item.row
            if row not in grouped_items:
                grouped_items[row] = []
                group_order.append(row)
            grouped_items[row].append(copy.copy(item))

        for row in group_order:
            items = grouped_items[row]
            for start in range(0, len(items), 5):
                container.add_item(discord.ui.ActionRow(*items[start:start + 5]))

    if not container.children:
        raise ValueError("Нельзя преобразовать пустой embed в Components V2.")

    layout.add_item(container)
    return layout


async def send_components_v2(
    sender: Callable[..., Awaitable[_T]],
    *,
    embed: discord.Embed,
    view: Optional[discord.ui.View] = None,
    file_components: Optional[Sequence[discord.File]] = None,
    **kwargs: Any,
) -> _T:
    content = kwargs.get("content")
    if content not in (None, ""):
        raise ValueError("Components V2 нельзя отправлять вместе с обычным content.")
    kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())
    return await sender(
        view=create_components_v2_view(embed, view, file_components),
        **kwargs,
    )
