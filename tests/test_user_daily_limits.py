"""Per-user daily image quota parsing, priority, chat commands, and persistence tests."""

import contextvars
import copy
import json
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import test_custom_endpoint as fixtures


main = fixtures.main_module
models = sys.modules[f"{fixtures.PACKAGE_NAME}.models"]
OmniDrawPlugin = fixtures.OmniDrawPlugin
REQUEST_BODY = contextvars.ContextVar("user_limit_page_request_body", default=None)


class _PageRequest:
    content_length = None
    args = {}

    async def get_json(self, **kwargs):
        return copy.deepcopy(REQUEST_BODY.get())


class _NativeConfig(dict):
    def __init__(self, path, values):
        super().__init__(copy.deepcopy(values))
        self.config_path = str(path)
        self.save_config()

    def save_config(self):
        Path(self.config_path).write_text(json.dumps(self, ensure_ascii=False, indent=2), encoding="utf-8")


class _PageContext:
    def __init__(self):
        self.routes = {}
        self.updates = []

    def register_web_api(self, path, handler, methods, description):
        self.routes[path] = (handler, methods)

    def update_config(self, config):
        self.updates.append(copy.deepcopy(config))


class _FakeReply:
    def __init__(self, msg_id="reply-1"):
        self.id = msg_id


class _FakeEvent:
    def __init__(
        self,
        sender_id="10001",
        group_id="",
        message_str="",
        messages=None,
        self_id="999999",
        is_admin=False,
        sender_name="",
    ):
        self._sender_id = str(sender_id)
        self._group_id = str(group_id)
        self.message_str = message_str
        self._self_id = str(self_id)
        self._is_admin = is_admin
        self.role = "admin" if is_admin else "member"
        self._sender_name = sender_name
        self.message_obj = type(
            "MsgObj",
            (),
            {
                "message": list(messages or ([fixtures._Plain(message_str)] if message_str else [])),
                "message_str": message_str,
                "self_id": self._self_id,
            },
        )()

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        return self._sender_name or self._sender_id

    def get_group_id(self):
        return self._group_id

    def get_self_id(self):
        return self._self_id

    def is_admin(self):
        return self._is_admin

    def plain_result(self, text):
        return text


class UserDailyLimitsModelTest(unittest.TestCase):
    def test_parse_and_format_supports_delimiters_comments_duplicates_and_types(self):
        raw = (
            "# 注释行\n"
            "10001:50\n"
            "10002：12\n"
            "10003 = 0\n"
            "user_a 7, user_b:9; 10001:35\n"
            "bad-line\n"
            "10004:-3\n"
        )
        parsed = models.parse_user_daily_limits(raw)
        self.assertEqual(
            parsed,
            {
                "10001": 35,
                "10002": 12,
                "10003": 0,
                "user_a": 7,
                "user_b": 9,
            },
        )
        self.assertEqual(
            models.format_user_daily_limits(parsed),
            "10001:35\n10002:12\n10003:0\nuser_a:7\nuser_b:9",
        )
        self.assertEqual(
            models.parse_user_daily_limits({"u1": "10", "u2": 0, "bad": -1, "flag": True}),
            {"u1": 10, "u2": 0},
        )
        self.assertEqual(
            models.parse_user_daily_limits(["u1:5", "u2=0", "invalid"]),
            {"u1": 5, "u2": 0},
        )

    def test_plugin_config_from_dict_normalizes_user_daily_limits(self):
        with tempfile.TemporaryDirectory(prefix="omnidraw-model-limit-") as td:
            payload = {
                "usage_config": {
                    "enable_daily_limit": False,
                    "daily_image_limit": 20,
                    "user_daily_limits": "10001 = 50\n10002:0",
                    "group_daily_limits": "123456:5\n654321 = 0",
                }
            }
            cfg = models.PluginConfig.from_dict(payload, td, cleanup_persona_refs=False)
            self.assertEqual(cfg.user_daily_limits, {"10001": 50, "10002": 0})
            self.assertEqual(cfg.group_daily_limits, {"123456": 5, "654321": 0})
            self.assertEqual(payload["usage_config"]["user_daily_limits"], "10001:50\n10002:0")
            self.assertEqual(payload["usage_config"]["group_daily_limits"], "123456:5\n654321:0")


class UserDailyLimitsPluginTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="omnidraw-user-limit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "plugin_data"
        self.data_dir.mkdir(parents=True)
        seed = {
            "permission_config": {
                "usable_users": "",
                "allowed_users": "",
                "blocked_users": "",
                "unlimited_groups": "",
            },
            "usage_config": {
                "enable_daily_limit": False,
                "daily_image_limit": 20,
                "user_daily_limits": "",
                "enable_checkin": True,
                "checkin_bonus_min": 2,
                "checkin_bonus_max": 2,
            },
        }
        self.native = _NativeConfig(self.root / "native.json", seed)
        self.context = _PageContext()
        with patch.object(OmniDrawPlugin, "_resolve_data_dir", return_value=str(self.data_dir)):
            self.plugin = OmniDrawPlugin(self.context, self.native)

        request_patch = patch.object(main, "request", _PageRequest())
        jsonify_patch = patch.object(main, "jsonify", lambda payload: payload)
        request_patch.start()
        jsonify_patch.start()
        self.addCleanup(request_patch.stop)
        self.addCleanup(jsonify_patch.stop)

    async def asyncTearDown(self):
        await self.plugin.terminate()

    async def _save(self, payload):
        token = REQUEST_BODY.set(payload)
        try:
            response = await self.plugin.save_config_handler()
            return response if isinstance(response, tuple) else (response, 200)
        finally:
            REQUEST_BODY.reset(token)

    async def _collect(self, gen):
        items = []
        async for item in gen:
            items.append(item)
        return items

    async def test_custom_limits_enforce_boost_restrict_and_global_off(self):
        # 全局未开启，仅对 10002 单独限额 2 张；10003 不受限
        await self._save({
            "usage_config": {
                "enable_daily_limit": False,
                "daily_image_limit": 20,
                "user_daily_limits": "10001:5\n10002:2",
            }
        })
        ev_limited = _FakeEvent("10002")
        ev_other = _FakeEvent("10003")
        err, res = self.plugin._reserve_image_quota(ev_limited, 2)
        self.assertEqual((err, res), ("", 2))
        self.plugin._complete_image_quota(ev_limited, res, 2)

        err2, res2 = self.plugin._reserve_image_quota(ev_limited, 1)
        self.assertIn("额度不足", err2)
        self.assertIn("2 张（单独限额）", err2)
        self.assertEqual(res2, 0)

        self.assertEqual(self.plugin._reserve_image_quota(ev_other, 10), ("", 0))

        # 开启全局每日限额 3 张时，10001 仍按单独限额 5 张生效，10003 按 3 张生效
        await self._save({
            "usage_config": {
                "enable_daily_limit": True,
                "daily_image_limit": 3,
                "user_daily_limits": "10001:5\n10002:2",
            }
        })
        ev_boosted = _FakeEvent("10001")
        err_b, res_b = self.plugin._reserve_image_quota(ev_boosted, 5)
        self.assertEqual((err_b, res_b), ("", 5))
        err_o, res_o = self.plugin._reserve_image_quota(ev_other, 4)
        self.assertIn("3 张", err_o)
        self.assertEqual(res_o, 0)

    async def test_zero_custom_limit_blocks_until_checkin_bonus(self):
        await self._save({
            "usage_config": {
                "enable_daily_limit": True,
                "daily_image_limit": 20,
                "user_daily_limits": "10004:0",
                "enable_checkin": True,
                "checkin_bonus_min": 2,
                "checkin_bonus_max": 2,
            }
        })
        ev = _FakeEvent("10004")
        state = self.plugin._image_quota_state(ev)
        self.assertTrue(state["limit_enabled"])
        self.assertTrue(state["is_custom_limit"])
        self.assertEqual(state["base_limit"], 0)
        self.assertEqual(state["remaining"], 0)

        err, res = self.plugin._reserve_image_quota(ev, 1)
        self.assertIn("已使用 0/0 张（单独限额）", err)
        self.assertEqual(res, 0)
        self.assertIn("0/0 张（单独限额）", self.plugin._image_quota_error_message(ev, 1))

        checkin_replies = await self._collect(self.plugin.cmd_checkin(ev))
        self.assertIn("+2 张", checkin_replies[0])
        self.assertIn("单独限额 0 + 签到 2", checkin_replies[0])

        repeat_replies = await self._collect(self.plugin.cmd_checkin(ev))
        self.assertIn("已经签到过", repeat_replies[0])
        self.assertIn("单独限额 0 + 签到 2", repeat_replies[0])

        err_after, res_after = self.plugin._reserve_image_quota(ev, 2)
        self.assertEqual((err_after, res_after), ("", 2))
        self.plugin._complete_image_quota(ev, res_after, 2)
        stats = self.plugin._current_usage_stats()["users"]["10004"]
        self.assertEqual(stats["access_level"], "custom_limit")

    async def test_access_priority_hierarchy(self):
        # 优先级：黑名单 > 可使用白名单 > 用户白名单 > 单独用户限额 > 群组白名单 > 全局限额
        await self._save({
            "permission_config": {
                "usable_users": "10001\n10002\n10003\n10005\n10006",
                "blocked_users": "10006",
                "allowed_users": "10002",
                "unlimited_groups": "88888",
            },
            "usage_config": {
                "enable_daily_limit": True,
                "daily_image_limit": 20,
                "user_daily_limits": "10001:4\n10002:4\n10004:4\n10006:4",
            },
        })

        # 1. 黑名单覆盖单独限额
        err_blocked, _ = self.plugin._reserve_image_quota(_FakeEvent("10006", group_id="88888"), 1)
        self.assertIn("黑名单", err_blocked)

        # 2. 不在可使用白名单也拦截（即使在单独限额里）
        err_not_usable, _ = self.plugin._reserve_image_quota(_FakeEvent("10004", group_id="88888"), 1)
        self.assertIn("可使用人员白名单", err_not_usable)

        # 3. 用户白名单优先于单独限额（不限次数）
        s_whitelist = self.plugin._access_status(_FakeEvent("10002"))
        self.assertTrue(s_whitelist["unlimited"])
        self.assertEqual(s_whitelist["level"], "unlimited_user")
        self.assertEqual(self.plugin._reserve_image_quota(_FakeEvent("10002"), 50), ("", 0))

        # 4. 单独用户限额优先于群组白名单
        ev_custom_in_group = _FakeEvent("10001", group_id="88888")
        s_custom = self.plugin._access_status(ev_custom_in_group)
        self.assertFalse(s_custom["unlimited"])
        self.assertEqual(s_custom["level"], "custom_limit")
        err_custom, _ = self.plugin._reserve_image_quota(ev_custom_in_group, 5)
        self.assertIn("4 张（单独限额）", err_custom)

        # 5. 同群普通成员仍走群组白名单不限次数
        s_group = self.plugin._access_status(_FakeEvent("10005", group_id="88888"))
        self.assertTrue(s_group["unlimited"])
        self.assertEqual(s_group["level"], "unlimited_group")

        # 6. 私聊或非白名单群按全局 20 判定
        s_global = self.plugin._access_status(_FakeEvent("10005", group_id="77777"))
        self.assertFalse(s_global["unlimited"])
        self.assertEqual(self.plugin._image_quota_state(_FakeEvent("10005", group_id="77777"))["base_limit"], 20)

    def test_concurrent_reservation_with_custom_limit_is_atomic(self):
        self.plugin._save_page_config({
            "usage_config": {
                "enable_daily_limit": False,
                "user_daily_limits": "10001:2",
            }
        })
        start = threading.Barrier(3)
        results = []
        lock = threading.Lock()

        def worker():
            start.wait(timeout=5)
            out = self.plugin._reserve_image_quota(_FakeEvent("10001"), 2)
            with lock:
                results.append(out)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        start.wait(timeout=5)
        for t in threads:
            t.join(timeout=5)

        self.assertEqual(sorted(r for _, r in results), [0, 2])
        self.assertEqual(sum(1 for msg, _ in results if "额度不足" in msg), 1)

    async def test_admin_and_user_quota_commands(self):
        # 1. /设置限额 用户ID 张数 & /设置限额 用户ID:张数
        out = await self._collect(self.plugin.cmd_set_user_limit(_FakeEvent("90001", is_admin=True), "10001", "50"))
        self.assertIn("10001", out[0])
        self.assertIn("50 张", out[0])
        self.assertEqual(self.plugin.plugin_config.user_daily_limits["10001"], 50)

        out_colon = await self._collect(
            self.plugin.cmd_set_user_limit(_FakeEvent("90001", message_str="/设置限额 10002:0", is_admin=True), "10002:0")
        )
        self.assertIn("0 张", out_colon[0])
        self.assertIn("基础额度为 0 张", out_colon[0])

        # 2. @目标 + 前导 @bot 唤醒不受干扰
        ev_at = _FakeEvent(
            sender_id="90001",
            message_str="/设置限额 @张三 15",
            messages=[
                fixtures._At("999999"),
                fixtures._Plain(" /设置限额 "),
                fixtures._At("20001"),
                fixtures._Plain(" 15"),
            ],
            is_admin=True,
        )
        out_at = await self._collect(self.plugin.cmd_set_user_limit(ev_at, "@张三", "15"))
        self.assertIn("20001", out_at[0])
        self.assertEqual(self.plugin.plugin_config.user_daily_limits["20001"], 15)

        # 3. 与用户白名单重叠时给出优先级提醒
        await self._save({"permission_config": {"allowed_users": "30001"}})
        out_wl = await self._collect(self.plugin.cmd_set_user_limit(_FakeEvent("90001", is_admin=True), "30001", "8"))
        self.assertIn("用户白名单", out_wl[0])

        # 4. /查看限额
        view_out = await self._collect(self.plugin.cmd_view_user_limits(_FakeEvent("90001", is_admin=True)))
        self.assertIn("10001: 50 张/日", view_out[0])
        self.assertIn("20001: 15 张/日", view_out[0])
        self.assertIn("30001: 8 张/日", view_out[0])
        self.assertIn("用户白名单生效中", view_out[0])

        # 5. /额度 查询（个人查询 + 非管理员禁查他人 + 管理员查 @他人）
        self.plugin._record_generated_images(_FakeEvent("10001"), 3)
        self_quota = await self._collect(self.plugin.cmd_quota(_FakeEvent("10001", message_str="/额度")))
        self.assertIn("单独用户限额", self_quota[0])
        self.assertIn("3/50 张（单独限额）", self_quota[0])
        self.assertIn("剩余 47 张", self_quota[0])

        denied_other = await self._collect(self.plugin.cmd_quota(_FakeEvent("10001", message_str="/额度 20001"), "20001"))
        self.assertIn("仅管理员可查询其他用户", denied_other[0])

        admin_query_at = await self._collect(
            self.plugin.cmd_quota(
                _FakeEvent(
                    sender_id="90001",
                    message_str="/额度 @张三",
                    messages=[fixtures._Plain("/额度 "), fixtures._At("20001")],
                    is_admin=True,
                )
            )
        )
        self.assertIn("用户 20001", admin_query_at[0])
        self.assertIn("0/15 张", admin_query_at[0])

        # 6. /设置限额 取消 & /删除限额 @用户 & 非法参数提示
        del_via_set = await self._collect(self.plugin.cmd_set_user_limit(_FakeEvent("90001", is_admin=True), "10002", "取消"))
        self.assertIn("已取消用户 10002", del_via_set[0])
        self.assertNotIn("10002", self.plugin.plugin_config.user_daily_limits)

        del_via_cmd = await self._collect(
            self.plugin.cmd_delete_user_limit(
                _FakeEvent(
                    sender_id="90001",
                    message_str="/删除限额",
                    messages=[_FakeReply(), fixtures._Plain("/删除限额 "), fixtures._At("20001")],
                    is_admin=True,
                )
            )
        )
        self.assertIn("已移除用户 20001", del_via_cmd[0])
        self.assertNotIn("20001", self.plugin.plugin_config.user_daily_limits)

        bad_out = await self._collect(self.plugin.cmd_set_user_limit(_FakeEvent("90001", is_admin=True), "10001", "abc"))
        self.assertIn("用法: /设置限额", bad_out[0])

    async def test_page_roundtrip_clear_and_stats_export(self):
        self.assertTrue(self.plugin._has_config_payload({"usage_config": {"user_daily_limits": "10001:10"}}))

        await self._save({"usage_config": {"user_daily_limits": "10001:50\n10002:5"}})
        self.assertEqual(self.plugin.raw_config["usage_config"]["user_daily_limits"], "10001:50\n10002:5")
        self.plugin._record_generated_images(_FakeEvent("10001"), 4)

        stats = self.plugin._usage_stats_for_page()
        self.assertTrue(stats["quota"]["enabled"])
        self.assertEqual(stats["quota"]["user_daily_limits"], {"10001": 50, "10002": 5})
        self.assertEqual(stats["quota"]["custom_limit_count"], 2)
        self.assertEqual(stats["users"][0]["custom_limit"], 50)
        self.assertEqual(stats["users"][0]["access_level"], "custom_limit")

        # 修改为只保留 10001，10002 必须彻底移除（字符串覆盖，无 dict 残留键）
        await self._save({"usage_config": {"user_daily_limits": "10001:12"}})
        self.assertEqual(self.plugin.plugin_config.user_daily_limits, {"10001": 12})

        # 清空为空字符串后彻底恢复为空
        await self._save({"usage_config": {"user_daily_limits": ""}})
        self.assertEqual(self.plugin.plugin_config.user_daily_limits, {})
        page_cfg = await self.plugin.get_page_config_handler()
        self.assertEqual(page_cfg["usage_config"]["user_daily_limits"], "")

    async def test_group_daily_limits_cross_group_shared_usage_and_global_fallback(self):
        # A 群未设置，走全局默认 13 张；B 群（2002）设置为每用户 5 张
        await self._save({
            "usage_config": {
                "enable_daily_limit": True,
                "daily_image_limit": 13,
                "group_daily_limits": "2002:5",
            }
        })
        ev_u1_a = _FakeEvent("10001", group_id="1001")
        ev_u1_b = _FakeEvent("10001", group_id="2002")
        ev_u2_b = _FakeEvent("10002", group_id="2002")

        # 10001 在 A 群画 5 张后，去 B 群即达到 5/5（共用已用张数，按当前群上限判定）
        err, res = self.plugin._reserve_image_quota(ev_u1_a, 5)
        self.assertEqual((err, res), ("", 5))
        self.plugin._complete_image_quota(ev_u1_a, res, 5)

        err_b, res_b = self.plugin._reserve_image_quota(ev_u1_b, 1)
        self.assertIn("已使用 5/5 张（本群限额）", err_b)
        self.assertIn("剩余 0 张", err_b)
        self.assertEqual(res_b, 0)

        # 但 10001 回到 A 群仍可继续画剩余 8 张
        err_a2, res_a2 = self.plugin._reserve_image_quota(ev_u1_a, 8)
        self.assertEqual((err_a2, res_a2), ("", 8))
        self.plugin._complete_image_quota(ev_u1_a, res_a2, 8)

        # B 群另一个成员 10002 拥有自己独立的 5 张额度
        err_u2, res_u2 = self.plugin._reserve_image_quota(ev_u2_b, 5)
        self.assertEqual((err_u2, res_u2), ("", 5))
        self.plugin._complete_image_quota(ev_u2_b, res_u2, 5)

        # 若 10003 在 B 群画满 5 张后去 A 群，仍可继续画剩余 8 张（合计 13 张）
        ev_u3_b = _FakeEvent("10003", group_id="2002")
        ev_u3_a = _FakeEvent("10003", group_id="1001")
        err3_b, res3_b = self.plugin._reserve_image_quota(ev_u3_b, 5)
        self.assertEqual((err3_b, res3_b), ("", 5))
        self.plugin._complete_image_quota(ev_u3_b, res3_b, 5)
        err3_a, res3_a = self.plugin._reserve_image_quota(ev_u3_a, 8)
        self.assertEqual((err3_a, res3_a), ("", 8))
        self.plugin._complete_image_quota(ev_u3_a, res3_a, 8)
        err3_a_over, _ = self.plugin._reserve_image_quota(ev_u3_a, 1)
        self.assertIn("已使用 13/13 张", err3_a_over)

    async def test_group_limits_priority_global_off_and_zero_checkin(self):
        # 全局关闭限额，仅给群 2002 设 0 张、群 3003 设 4 张，同时开启签到
        await self._save({
            "permission_config": {
                "allowed_users": "10002",
                "unlimited_groups": "4004",
            },
            "usage_config": {
                "enable_daily_limit": False,
                "daily_image_limit": 20,
                "user_daily_limits": "10005:8",
                "group_daily_limits": "2002:0\n3003:4\n4004:3",
                "enable_checkin": True,
                "checkin_bonus_min": 2,
                "checkin_bonus_max": 2,
            },
        })

        # 未配置的群 1001 不限次数
        self.assertEqual(self.plugin._reserve_image_quota(_FakeEvent("10001", group_id="1001"), 10), ("", 0))

        # 用户白名单 10002 在群 2002 仍不限次数
        self.assertEqual(self.plugin._reserve_image_quota(_FakeEvent("10002", group_id="2002"), 10), ("", 0))

        # 单独用户限额 10005（8 张）高于群限额 3003（4 张）
        s_user = self.plugin._image_quota_state(_FakeEvent("10005", group_id="3003"))
        self.assertEqual(s_user["limit_source"], "user")
        self.assertEqual(s_user["base_limit"], 8)

        # 群组白名单 4004 高于 group_daily_limits
        self.assertEqual(self.plugin._reserve_image_quota(_FakeEvent("10001", group_id="4004"), 10), ("", 0))

        # 群 2002 设为 0 张：拦截并允许 /签到 领 2 张后放行
        ev_zero = _FakeEvent("10009", group_id="2002")
        err_z, _ = self.plugin._reserve_image_quota(ev_zero, 1)
        self.assertIn("0/0 张（本群限额）", err_z)

        checkin_out = await self._collect(self.plugin.cmd_checkin(ev_zero))
        self.assertIn("本群限额 0 + 签到 2", checkin_out[0])
        err_after, res_after = self.plugin._reserve_image_quota(ev_zero, 2)
        self.assertEqual((err_after, res_after), ("", 2))
        self.plugin._complete_image_quota(ev_zero, res_after, 2)
        self.assertEqual(self.plugin._current_usage_stats()["users"]["10009"]["access_level"], "group_limit")

    async def test_group_limit_chat_commands_and_page_roundtrip(self):
        # 在 B 群内直接省略群号：/设置群限额 5
        out_cur = await self._collect(
            self.plugin.cmd_set_group_limit(_FakeEvent("90001", group_id="2002", is_admin=True), "5")
        )
        self.assertIn("群 2002", out_cur[0])
        self.assertIn("每人 5 张", out_cur[0])
        self.assertEqual(self.plugin.plugin_config.group_daily_limits["2002"], 5)

        # 显式指定群号（冒号写法 + 群白名单提醒）
        await self._save({"permission_config": {"unlimited_groups": "4004"}})
        out_wl = await self._collect(
            self.plugin.cmd_set_group_limit(
                _FakeEvent("90001", message_str="/设置群限额 4004:8", is_admin=True), "4004:8"
            )
        )
        self.assertIn("群组白名单", out_wl[0])

        # 私聊省略群号应提示用法
        out_priv = await self._collect(
            self.plugin.cmd_set_group_limit(_FakeEvent("90001", group_id="", is_admin=True), "5")
        )
        self.assertIn("私聊中请显式指定群号", out_priv[0])

        # /查看限额 展示按群聊限额
        view_out = await self._collect(self.plugin.cmd_view_user_limits(_FakeEvent("90001", is_admin=True)))
        self.assertIn("按群聊限额", view_out[0])
        self.assertIn("群 2002: 每人 5 张/日", view_out[0])
        self.assertIn("群白名单生效中", view_out[0])

        # /额度 在群 2002 显示「本群限额」
        self.plugin._record_generated_images(_FakeEvent("10001", group_id="2002"), 2)
        quota_out = await self._collect(self.plugin.cmd_quota(_FakeEvent("10001", group_id="2002", message_str="/额度")))
        self.assertIn("群聊每日限额", quota_out[0])
        self.assertIn("2/5 张（本群限额）", quota_out[0])
        self.assertIn("剩余 3 张", quota_out[0])

        # /删除群限额（群内省略群号） & Page 往返与清空
        del_out = await self._collect(
            self.plugin.cmd_delete_group_limit(_FakeEvent("90001", group_id="2002", is_admin=True))
        )
        self.assertIn("已移除群 2002", del_out[0])
        self.assertNotIn("2002", self.plugin.plugin_config.group_daily_limits)

        await self._save({"usage_config": {"group_daily_limits": "2002:5\n3003:10"}})
        self.assertTrue(self.plugin._has_config_payload({"usage_config": {"group_daily_limits": "2002:5"}}))
        stats = self.plugin._usage_stats_for_page()
        self.assertEqual(stats["quota"]["group_daily_limits"], {"2002": 5, "3003": 10})
        self.assertEqual(stats["quota"]["group_limit_count"], 2)
        self.assertEqual(stats["users"][0]["group_limit"], 5)

        await self._save({"usage_config": {"group_daily_limits": ""}})
        self.assertEqual(self.plugin.plugin_config.group_daily_limits, {})
        self.assertEqual((await self.plugin.get_page_config_handler())["usage_config"]["group_daily_limits"], "")

    def test_frontend_html_bindings_and_js_helpers_contract(self):
        page_dir = Path(__file__).resolve().parents[1] / "pages" / "插件配置"
        html = (page_dir / "index.html").read_text(encoding="utf-8")
        js = (page_dir / "app.js").read_text(encoding="utf-8")

        ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)))
        bound_ids = set(re.findall(r'byId\("([^"$]+)"\)', js))
        self.assertTrue(bound_ids.issubset(set(ids)), f"Missing controls: {bound_ids - set(ids)}")
        self.assertIn("usage_user_daily_limits", ids)
        self.assertIn("usage_group_daily_limits", ids)

        # 用 Node 验证 app.js 中的解析与校验函数语法及行为
        try:
            node_out = subprocess.run(
                [
                    "node",
                    "-e",
                    (
                        "const fs=require('fs'),vm=require('vm');"
                        "const src=fs.readFileSync('pages/插件配置/app.js','utf8');"
                        "const m=src.match(/const USER_DAILY_LIMIT_LINE_RE[\\s\\S]*?function normalizeUsageConfig[\\s\\S]*?\\n\\}/);"
                        "if(!m) throw new Error('helpers not found');"
                        "const ctx={normalizeBool:(v)=>Boolean(v)};"
                        "vm.runInNewContext(m[0], ctx);"
                        "const parsed=ctx.parseUserDailyLimits('10001:50\\n10002=0\\n10003：12');"
                        "if(parsed['10001']!==50||parsed['10002']!==0||parsed['10003']!==12) throw new Error('parse mismatch');"
                        "if(ctx.normalizeUserDailyLimitsText('10001 = 50\\n10002 0')!=='10001:50\\n10002:0') throw new Error('format mismatch');"
                        "if(!ctx.validateUserDailyLimitsText('10001:bad')) throw new Error('expected invalid error');"
                        "if(!ctx.validateDailyLimitsText('123456:bad','按群聊限额','123456789:5').includes('群号:张数')) throw new Error('expected group error');"
                        "if(ctx.validateUserDailyLimitsText('# comment\\n10001:5')) throw new Error('unexpected error');"
                        "console.log('OK');"
                    ),
                ],
                cwd=str(Path(__file__).resolve().parents[1]),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(node_out.stdout.strip(), "OK")
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    unittest.main()
