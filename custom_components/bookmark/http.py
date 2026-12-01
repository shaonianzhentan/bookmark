"""收藏数据的存储读写与 HTTP 接口。

存储按 HA 用户区分：实际数据文件为 ``<config>/.storage/bookmark_<user_id>.html``，
内容就是浏览器通用的标准 Netscape Bookmark HTML（与 Edge 导出的
``favorites_2026_11_9.html`` 同格式）。旧版全局 ``.storage/bookmark.html``
保留作迁移种子：用户首次读取且无自己的文件时以其为初始数据。

Python 在读取时把 HTML 转换成标准收藏树、写入时再序列化回 HTML；
前端始终只接触标准树，不解析任何收藏文件。所有转换都在 ``convert.py``。
"""
from __future__ import annotations

import logging
import os
from http import HTTPStatus
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import STORAGE_DIR

from .const import API_NAME, API_URL, DOMAIN
from .convert import (
    apply_import,
    empty_document,
    import_document,
    normalize_document,
    parse_netscape_html,
    to_bookmarks_json,
    to_netscape_html,
)

_LOGGER = logging.getLogger(__name__)

# 旧版全局存储文件：作为每个用户首次使用时的迁移种子
LEGACY_STORAGE_FILE = f"{STORAGE_DIR}/bookmark.html"


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as file:
        return file.read()


def _write_text(path: str, text: str) -> None:
    """原子写入，避免写到一半留下损坏的标准收藏文件。"""
    tmp = f"{path}.tmp"
    # 固定 LF，避免 Windows 文本模式把标准收藏 HTML 写成 CRLF
    with open(tmp, "w", encoding="utf-8", newline="\n") as file:
        file.write(text)
    os.replace(tmp, path)


def _user_storage_file(hass: HomeAssistant, request) -> str:
    """根据请求认证态推导当前用户的存储文件路径。

    HA 的 auth 中间件会把认证用户放进 request["hass_user"]；
    未认证场景（理论上不会出现，兜底用）共用一个隔离键。
    """
    user = request.get("hass_user")
    user_id = getattr(user, "id", None) or "shared"
    return f"{STORAGE_DIR}/bookmark_{user_id}.html"


def load_document(hass: HomeAssistant, storage_file: str) -> dict[str, Any]:
    """读取当前用户的标准收藏 HTML 并转换成标准收藏树。

    用户尚无自己的收藏文件时，把旧版全局 bookmark.html 作为初始数据
    迁移过来（只读不改旧文件，用户首次保存后即各自独立）。
    """
    html_path = hass.config.path(storage_file)
    if not os.path.exists(html_path):
        legacy_path = hass.config.path(LEGACY_STORAGE_FILE)
        if os.path.exists(legacy_path):
            try:
                return parse_netscape_html(_read_text(legacy_path))
            except OSError as err:
                _LOGGER.warning("无法读取旧收藏文件 %s：%s", legacy_path, err)
                return empty_document()
        return empty_document()
    try:
        return parse_netscape_html(_read_text(html_path))
    except FileNotFoundError:
        return empty_document()
    except OSError as err:
        _LOGGER.warning("无法读取收藏文件 %s：%s", html_path, err)
        return empty_document()


def save_document(hass: HomeAssistant, doc: dict[str, Any], storage_file: str) -> None:
    """把标准收藏树序列化回标准收藏 HTML 后落盘到当前用户的文件。"""
    _write_text(hass.config.path(storage_file), to_netscape_html(doc))


class BookmarkView(HomeAssistantView):
    """收藏数据：GET 读取整份文档，POST 保存整份文档。"""

    url = API_URL
    name = API_NAME
    cors_allowed = True

    async def get(self, request):
        hass = request.app["hass"]
        storage_file = _user_storage_file(hass, request)
        doc = await hass.async_add_executor_job(load_document, hass, storage_file)
        return self.json(doc)

    async def post(self, request):
        hass = request.app["hass"]
        try:
            payload = await request.json()
        except (ValueError, TypeError):
            return self.json_message("Invalid JSON", HTTPStatus.BAD_REQUEST)

        doc = normalize_document(payload)
        if doc is None:
            return self.json_message("Invalid bookmark document", HTTPStatus.BAD_REQUEST)

        storage_file = _user_storage_file(hass, request)
        await hass.async_add_executor_job(save_document, hass, doc, storage_file)
        return self.json(doc)


class BookmarkImportView(HomeAssistantView):
    """导入标准收藏数据：Python 侧完成格式识别、转换与合并/覆盖。"""

    url = f"{API_URL}/import"
    name = f"api:{DOMAIN}:import"
    cors_allowed = True

    async def post(self, request):
        hass = request.app["hass"]
        try:
            payload = await request.json()
        except (ValueError, TypeError):
            return self.json_message("Invalid JSON", HTTPStatus.BAD_REQUEST)
        if not isinstance(payload, dict):
            return self.json_message("Invalid JSON", HTTPStatus.BAD_REQUEST)

        try:
            incoming = import_document(
                payload.get("content", ""), payload.get("filename", "")
            )
        except (ValueError, TypeError) as err:
            return self.json_message(str(err), HTTPStatus.BAD_REQUEST)

        # mode 缺省或非法值时由 apply_import 回退到「合并」
        mode = payload.get("mode", "merge")
        storage_file = _user_storage_file(hass, request)
        current = await hass.async_add_executor_job(load_document, hass, storage_file)
        doc, count = apply_import(current, incoming, mode)
        await hass.async_add_executor_job(save_document, hass, doc, storage_file)
        return self.json({"doc": doc, "count": count, "mode": (
            "replace" if str(mode or "merge").lower() == "replace" else "merge"
        )})


class BookmarkExportView(HomeAssistantView):
    """导出标准收藏数据：format=html（默认）或 format=json。

    html 分支输出的就是 ``bookmark.html`` 所使用的标准 Netscape Bookmark HTML。
    """

    url = f"{API_URL}/export"
    name = f"api:{DOMAIN}:export"
    cors_allowed = True

    async def get(self, request):
        hass = request.app["hass"]
        fmt = request.query.get("format", "html")
        doc = await hass.async_add_executor_job(
            load_document, hass, _user_storage_file(hass, request)
        )
        if fmt == "json":
            return web.Response(
                body=to_bookmarks_json(doc).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
        return web.Response(
            body=to_netscape_html(doc).encode("utf-8"),
            headers={"Content-Type": "text/html; charset=utf-8"},
        )


