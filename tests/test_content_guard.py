"""OmniDraw shared local CPU image content guard tests."""

import asyncio
from io import BytesIO
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np
from PIL import Image, ImageDraw

import test_custom_endpoint as fixtures


main = fixtures.main_module
OmniDrawPlugin = fixtures.OmniDrawPlugin
content_guard_mod = sys.modules[f"{fixtures.PACKAGE_NAME}.core.content_guard"]
ContentGuard = content_guard_mod.ContentGuard
ReferenceLibrary = sys.modules[f"{fixtures.PACKAGE_NAME}.core.reference_library"].ReferenceLibrary


def _img_bytes(color, pattern="blob", size=(96, 96)) -> bytes:
    im = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(im)
    if pattern == "blob":
        draw.ellipse((10, 10, 62, 68), fill=(250, 240, 220))
        draw.rectangle((54, 56, 88, 88), fill=(25, 35, 95))
    elif pattern == "circle":
        draw.ellipse((16, 16, 80, 80), fill=(255, 255, 255))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _color_embedder(im: Image.Image) -> np.ndarray:
    arr = np.asarray(im.convert("RGB"), dtype=np.float32)
    vec = np.zeros(8, dtype=np.float32)
    vec[:3] = arr.mean(axis=(0, 1)) + 1.0
    return vec


class _FakeBot:
    def __init__(self, roles=None):
        self.roles = roles or {"99999": "admin", "20002": "member"}
        self.bans = []

    async def get_group_member_info(self, group_id: int, user_id: int):
        return {"role": self.roles.get(str(user_id), "member")}

    async def set_group_ban(self, group_id: int, user_id: int, duration: int):
        self.bans.append((group_id, user_id, duration))


class _FakeCtx:
    def register_web_api(self, *args, **kwargs):
        pass

    def update_config(self, *args, **kwargs):
        pass


class _FakeEvent:
    def __init__(self, message_str="", messages=None, bot=None, group_id="10001", sender_id="20002"):
        self.message_str = message_str
        self.message_obj = types.SimpleNamespace(
            message=list(messages or []),
            sender=types.SimpleNamespace(user_id=sender_id),
            group_id=group_id,
        )
        self.unified_msg_origin = f"aiocqhttp:GroupMessage:{group_id}"
        self.bot = bot or _FakeBot()
        self._group_id = group_id
        self._sender_id = sender_id
        self._self_id = "99999"
        self.stopped = False

    def get_message_str(self):
        return self.message_str

    def get_messages(self):
        return self.message_obj.message

    def get_group_id(self):
        return self._group_id

    def get_sender_id(self):
        return self._sender_id

    def get_self_id(self):
        return self._self_id

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return ("plain", text)

    def chain_result(self, chain):
        return ("chain", chain)


class OmniDrawContentGuardTests(unittest.TestCase):
    def _make_plugin(self, root: Path, **guard_overrides):
        omni_dir = root / "plugin_data" / "astrbot_plugin_omnidraw"
        shared_dir = root / "plugin_data" / "pic_toolbox"
        omni_dir.mkdir(parents=True, exist_ok=True)
        shared_dir.mkdir(parents=True, exist_ok=True)
        cfg = {
            "enable_content_guard": True,
            "guard_ban_seconds": 30,
            "guard_ban_probability": 0.0,
            "guard_threshold": 0.90,
            "guard_shared_data_dir": str(shared_dir),
            "daily_image_limit": 5,
        }
        cfg.update(guard_overrides)
        with patch.object(main, "get_astrbot_data_path", return_value=str(root)):
            plugin = OmniDrawPlugin(_FakeCtx(), config=cfg)
        plugin._guard._custom_embedder = _color_embedder
        return plugin, shared_dir, omni_dir

    def test_hot_reloads_shared_rules_from_pic_toolbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin, shared_dir, _ = self._make_plugin(root)

            # 模拟 pic_toolbox 进程新建分类并写入参考图
            writer = ContentGuard(shared_dir, embedder=_color_embedder)
            time.sleep(0.02)
            rule = writer.upsert_rule(name="新梗", reply="禁止新梗")
            bad = _img_bytes((220, 30, 30))
            writer.add_ref(rule.id, bad, "bad.png")

            q = root / "query.png"
            q.write_bytes(bad)
            res = plugin._guard.check_image(q, "画")
            self.assertTrue(res.blocked)
            self.assertEqual(res.rule_name, "新梗")
            self.assertEqual(res.reply, "禁止新梗")

    def test_reference_library_draw_video_tool_and_selfie_persona_exempt(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                plugin, shared_dir, omni_dir = self._make_plugin(root, guard_ban_probability=0.0)
                bad_bytes = _img_bytes((220, 30, 30), pattern="blob")
                bad_path = omni_dir / "temp_images" / "bad.png"
                bad_path.parent.mkdir(parents=True, exist_ok=True)
                bad_path.write_bytes(bad_bytes)
                plugin._guard.add_ref("xiongmiao", bad_bytes, "bad.png")

                # 1. /参考图 词条 保存时拦截，且不写入 SQLite
                evt_ref = _FakeEvent(message_str="/参考图 测试词条")
                with patch.object(plugin, "_get_event_reference_images", new=AsyncMock(return_value=[str(bad_path)])):
                    ref_res = [item async for item in plugin.cmd_reference_library(evt_ref, "测试词条", "")]
                self.assertEqual(ref_res, [("plain", "禁止熊喵喵")])
                self.assertFalse(ReferenceLibrary(str(omni_dir)).path.is_file())

                # 2. /画 命中时释放额度（不扣次）、发固定文案，概率 1.0 时只禁言不发文案
                evt_draw = _FakeEvent(message_str="/画 一只猫")
                with patch.object(plugin, "_get_event_reference_images", new=AsyncMock(return_value=[str(bad_path)])):
                    draw_res = [item async for item in plugin._run_draw_command(evt_draw, "画", "一只猫")]
                self.assertEqual(draw_res, [("plain", "禁止熊喵喵")])
                self.assertEqual(plugin._image_quota_state(evt_draw)["used"], 0)

                plugin._guard_ban_probability = 1.0
                bot = _FakeBot()
                evt_draw_ban = _FakeEvent(message_str="/画 一只猫", bot=bot)
                with patch.object(plugin, "_get_event_reference_images", new=AsyncMock(return_value=[str(bad_path)])):
                    draw_ban_res = [item async for item in plugin._run_draw_command(evt_draw_ban, "画", "一只猫")]
                self.assertEqual(draw_ban_res, [])
                self.assertEqual(bot.bans, [(10001, 20002, 30)])
                self.assertEqual(plugin._image_quota_state(evt_draw_ban)["used"], 0)

                # 3. /视频 与 LLM generate_image 工具拦截（无权禁言时降级提示）
                no_perm_bot = _FakeBot({"99999": "member", "20002": "member"})
                evt_vid = _FakeEvent(message_str="/视频 动起来", bot=no_perm_bot)
                with patch.object(plugin, "_get_event_reference_images", new=AsyncMock(return_value=[str(bad_path)])):
                    vid_res = [item async for item in plugin.cmd_video(evt_vid)]
                self.assertEqual(vid_res, [("plain", "禁止熊喵喵")])

                evt_tool = _FakeEvent(message_str="帮我画", bot=no_perm_bot)
                with patch.object(plugin, "_get_event_reference_images", new=AsyncMock(return_value=[str(bad_path)])):
                    tool_res = await plugin.tool_generate_image(evt_tool, prompt="画图")
                self.assertIn("禁止熊喵喵", tool_res)
                self.assertEqual(plugin._image_quota_state(evt_tool)["used"], 0)

                # 4. _run_selfie_generation：用户传入图被拦，但 Bot 自身 persona_ref_images 豁免
                plugin.plugin_config.persona_ref_images = [str(bad_path)]
                with patch.object(plugin, "_get_event_reference_images", new=AsyncMock(return_value=[str(bad_path)])):
                    with self.assertRaises(main.BlockedImageError):
                        await plugin._run_selfie_generation(evt_tool, "比耶", 1)

                with patch.object(plugin, "_get_event_reference_images", new=AsyncMock(return_value=[])), \
                     patch.object(plugin.prompt_optimizer, "optimize", new=AsyncMock(return_value=["比耶"])), \
                     patch.object(main.ChainManager, "run_chain_with_metadata", new=AsyncMock(return_value=main.ChainRunResult(image_url="http://example.com/ok.png", provider_id="p", model="m", elapsed_seconds=0.1))):
                    ok_selfie = await plugin._run_selfie_generation(evt_tool, "比耶", 1)
                self.assertEqual(len(ok_selfie["results"]), 1)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
