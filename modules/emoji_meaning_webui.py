"""表情包含义库维护页的宿主 WebUI 绑定（2.6.0）。

页面声明见插件根目录 ``webui.json`` 与 ``webui/emoji_meanings.html``。这里只提供
页面绑定的静态 ``@API``：分页列表（三种排序）、按 hash 取图、修改含义、禁用/启用、
批量重生成（入队即返回，生成由工作循环异步完成）、生成提示词的读取与覆盖。

约束（宿主 ``webui_extensions``）：单次调用 10 秒超时、返回 JSON ≤ 512 KiB、
同一插件最多 2 个在途 WebUI 请求——所以列表不带图片，图片单独按 hash 懒加载，
批量重生成只入队不等待生成。
"""

from __future__ import annotations

import asyncio
import base64
import io
import re
import time
from typing import Any, Dict, List, Optional

from maibot_sdk import API

from ..emoji_meanings import (
    ANIMATION_GENERATION_GUIDANCE,
    DEFAULT_GENERATION_PROMPT,
    LEGACY_KEY_PREFIX,
    detect_image_format,
)

# 原图直接回传的字节上限：base64 后约 453 KB，加上其余字段仍小于宿主 512 KiB 返回预算。
_ORIGINAL_IMAGE_MAX_BYTES = 340_000
# 超限时缩略图的最长边与 JPEG 质量（动图只取首帧做静态缩略图）。
_THUMBNAIL_MAX_EDGE = 320
_THUMBNAIL_QUALITY = 75

_IMAGE_HASH_PATTERN = re.compile(r"[0-9a-fA-F]{64}")


def _make_thumbnail(image_base64: str) -> Optional[str]:
    """把超限图片压成首帧 JPEG 缩略图（base64）；Pillow 缺失或解析失败返回 None。"""
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        with Image.open(io.BytesIO(base64.b64decode(image_base64, validate=False))) as image:
            image.seek(0)
            frame = image.convert("RGBA")
            background = Image.new("RGB", frame.size, "white")
            background.paste(frame, mask=frame.split()[-1])
            background.thumbnail((_THUMBNAIL_MAX_EDGE, _THUMBNAIL_MAX_EDGE), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            background.save(buffer, format="JPEG", quality=_THUMBNAIL_QUALITY)
            return base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception:
        return None


class EmojiMeaningWebUIMixin:
    """含义库维护页的查询与动作（全部绑定到本插件私有 API，public=False）。"""

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    @API("emoji_meanings.list", description="含义库分页列表：按收录时间/使用次数/最后使用时间排序", version="1")
    async def api_meanings_list(
        self,
        sort_by: str = "created_at",
        order: str = "desc",
        page: int = 1,
        page_size: int = 24,
        status: str = "all",
        keyword: str = "",
    ) -> Dict[str, Any]:
        if self._meaning_store is None:
            return {"available": False, "total": 0, "page": 1, "page_size": page_size, "items": []}
        page = max(1, int(page))
        page_size = max(1, min(100, int(page_size)))
        total, items = self._meaning_store.list_page(
            sort_by=sort_by,
            descending=(order != "asc"),
            offset=(page - 1) * page_size,
            limit=page_size,
            status=status,
            keyword=keyword,
        )
        return {
            "available": True,
            "enabled": bool(self.config.emoji_meaning.enabled),
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": items,
        }

    @API("emoji_meanings.image", description="按 hash 取表情包图片（超限自动缩略），供维护页显示实际内容", version="1")
    async def api_meanings_image(self, image_hash: str) -> Dict[str, Any]:
        empty = {"image_base64": "", "image_format": "", "source_format": "", "thumbnail": False}
        if self._meaning_store is None:
            return empty
        normalized_hash = str(image_hash or "").strip()
        if not normalized_hash:
            return empty
        # 遗留描述键（旧库迁移行）：先按描述在宿主 Images 表里找回真实 hash。
        if normalized_hash.startswith(LEGACY_KEY_PREFIX):
            description = normalized_hash[len(LEGACY_KEY_PREFIX):]
            try:
                rows = await self.ctx.db.query(
                    "Images", query_type="get",
                    filters={"description": description, "image_type": "emoji"}, limit=2,
                )
            except Exception:
                return empty
            if not isinstance(rows, list) or len(rows) != 1:
                return empty
            resolved = str(rows[0].get("image_hash") or "").strip()
            if not _IMAGE_HASH_PATTERN.fullmatch(resolved):
                return empty
            normalized_hash = resolved
        image_base64 = await self._load_emoji_bytes_by_hash(normalized_hash)
        if not image_base64:
            self.ctx.logger.debug(
                "维护页取图失败（hash=%s，宿主根=%d 个）：约定路径与 Images.full_path 均未读到文件",
                normalized_hash[:12], len(self._resolve_host_roots()),
            )
            return empty
        source_format = detect_image_format(image_base64)
        raw_size = len(image_base64) * 3 // 4
        if raw_size <= _ORIGINAL_IMAGE_MAX_BYTES:
            return {
                "image_base64": image_base64,
                "image_format": source_format,
                "source_format": source_format,
                "thumbnail": False,
            }
        thumbnail = await asyncio.to_thread(_make_thumbnail, image_base64)
        if not thumbnail:
            return empty
        return {
            "image_base64": thumbnail,
            "image_format": "jpeg",
            "source_format": source_format,
            "thumbnail": True,
        }

    @API("emoji_meanings.prompt", description="读取生成提示词：基础与动图时序说明各自的覆盖、配置与内置默认", version="1")
    async def api_meanings_prompt(self) -> Dict[str, Any]:
        override = self._meaning_store.get_prompt_override() if self._meaning_store is not None else ""
        config_prompt = self.config.emoji_meaning.generation_prompt.strip()
        effective = override or config_prompt or DEFAULT_GENERATION_PROMPT
        source = "override" if override else ("config" if config_prompt else "default")
        animation_override = self._meaning_store.get_animation_override() if self._meaning_store is not None else ""
        return {
            "override": override,
            "config_prompt": config_prompt,
            "default_prompt": DEFAULT_GENERATION_PROMPT,
            "effective": effective,
            "source": source,
            "animation_override": animation_override,
            "animation_default": ANIMATION_GENERATION_GUIDANCE,
            "animation_effective": animation_override or ANIMATION_GENERATION_GUIDANCE,
            "animation_source": "override" if animation_override else "default",
        }

    @API("emoji_meanings.usage", description="含义生成 token 消耗统计：24小时/7天/30天/累计", version="1")
    async def api_meanings_usage(self) -> Dict[str, Any]:
        if self._meaning_store is None:
            return {"available": False, "windows": {}}
        return {"available": True, "windows": self._meaning_store.token_usage_stats(time.time())}

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------

    @API("emoji_meanings.update_meaning", description="手动修改一条含义文本", version="1")
    async def api_meanings_update_meaning(self, image_hash: str, meaning: str) -> Dict[str, Any]:
        if self._meaning_store is None:
            return {"updated": False, "reason": "含义库不可用"}
        text = " ".join(str(meaning or "").split())
        if not text:
            return {"updated": False, "reason": "含义不能为空"}
        updated = self._meaning_store.update_meaning(image_hash, text)
        if updated:
            self.ctx.logger.info("维护页已修改表情包含义（hash=%s，长度 %d）", str(image_hash)[:12], len(text))
        return {"updated": updated}

    @API("emoji_meanings.set_ban", description="禁用/启用一条含义（禁用只登记标记，不删除记录）", version="1")
    async def api_meanings_set_ban(self, image_hash: str, banned: bool) -> Dict[str, Any]:
        if self._meaning_store is None:
            return {"updated": False, "reason": "含义库不可用"}
        normalized_hash = str(image_hash or "").strip()
        updated = self._meaning_store.set_ban(normalized_hash, bool(banned))
        if updated:
            if banned:
                self._meaning_banned.add(normalized_hash)
            else:
                self._meaning_banned.discard(normalized_hash)
            self.ctx.logger.info(
                "维护页已%s表情包含义（hash=%s，记录保留）",
                "禁用" if banned else "启用", normalized_hash[:12],
            )
        return {"updated": updated, "is_ban": bool(banned)}

    @API("emoji_meanings.regenerate", description="批量重生成含义：入队即返回，由工作循环异步生成", version="1")
    async def api_meanings_regenerate(self, image_hashes: List[str]) -> Dict[str, Any]:
        if self._meaning_store is None:
            return {"queued": 0, "skipped_banned": 0, "skipped_missing": 0}
        wanted = [str(item or "").strip() for item in image_hashes]
        wanted = [item for item in wanted if item]
        known = self._meaning_store.known_hashes()
        descriptions = self._meaning_store.descriptions_for_hashes(wanted)
        queued = 0
        skipped_banned = 0
        skipped_missing = 0
        for image_hash in wanted:
            if image_hash not in known:
                skipped_missing += 1
                continue
            if image_hash in self._meaning_banned:
                skipped_banned += 1
                continue
            # 手动重生成可以复活"多次失败后放弃"的条目；在途任务由去重机制合并。
            self._meaning_abandoned.discard(image_hash)
            self._meaning_attempts.pop(image_hash, None)
            self._meaning_misses.pop(image_hash, None)
            if self._enqueue_emoji_meaning(image_hash, descriptions.get(image_hash, ""), force=True):
                queued += 1
        if queued:
            self.ctx.logger.info("维护页请求重生成 %d 条表情包含义（跳过禁用 %d / 不存在 %d）", queued, skipped_banned, skipped_missing)
        return {"queued": queued, "skipped_banned": skipped_banned, "skipped_missing": skipped_missing}

    @API("emoji_meanings.set_prompt", description="保存维护页的提示词覆盖（空文本清除；动图说明参数缺省时不动）", version="1")
    async def api_meanings_set_prompt(self, prompt: str = "", animation_guidance: Optional[str] = None) -> Dict[str, Any]:
        if self._meaning_store is None:
            return {"saved": False, "reason": "含义库不可用"}
        text = str(prompt or "").strip()
        self._meaning_store.set_prompt_override(text)
        animation_saved = False
        if animation_guidance is not None:
            self._meaning_store.set_animation_override(str(animation_guidance))
            animation_saved = True
        self.ctx.logger.info(
            "维护页已%s生成提示词覆盖%s",
            "保存" if text else "清除",
            "，并更新动图时序说明" if animation_saved else "",
        )
        return {"saved": True, "override": text, "animation_saved": animation_saved}