import importlib
import io
import sqlite3
from contextlib import closing
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch

import test_custom_endpoint as fixtures


main = importlib.import_module(f"{fixtures.PACKAGE_NAME}.main")


class ReferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_duplicates_are_hidden_from_lookup_and_preview(self):
        with tempfile.TemporaryDirectory() as root:
            library = main.ReferenceLibrary(root)
            library.save("group", "塔菲", [("image/gif", b"gif")] * 2)
            with closing(sqlite3.connect(library.path)) as connection, connection:
                connection.execute("INSERT INTO refs VALUES (?, ?, ?, ?, ?)", ("group", "塔菲", 1, "image/gif", b"gif"))
            self.assertEqual(library.entries()[0]["count"], 1)
            self.assertEqual(library.images("group", "塔菲"), [("image/gif", b"gif")])
            self.assertIsNone(library.preview("group", "塔菲", 1))

    async def test_openai_edit_skips_uniform_gif_lead_in(self):
        from PIL import Image

        provider = importlib.import_module(f"{fixtures.PACKAGE_NAME}.providers.openai_impl")
        output = io.BytesIO()
        visible = Image.new("RGB", (8, 8), "white")
        visible.putpixel((0, 0), (255, 0, 0))
        Image.new("RGB", (8, 8), "white").save(output, "GIF", save_all=True, append_images=[visible])
        [(payload, mime)] = provider.prepare_edit_references([(output.getvalue(), "image/gif")])
        self.assertEqual(mime, "image/png")
        with Image.open(io.BytesIO(payload)) as still:
            self.assertEqual(still.getpixel((0, 0)), (255, 0, 0, 255))

    async def test_openai_edit_gif_reference_uses_first_frame(self):
        from PIL import Image

        provider = importlib.import_module(f"{fixtures.PACKAGE_NAME}.providers.openai_impl")
        output = io.BytesIO()
        Image.new("RGB", (8, 8), "red").save(
            output, "GIF", save_all=True, append_images=[Image.new("RGB", (8, 8), "blue")],
        )
        refs = [(output.getvalue(), "image/gif"), (b"other", "image/jpeg")]
        converted = provider.prepare_edit_references(refs)
        self.assertEqual(converted[0][1], "image/png")
        with Image.open(io.BytesIO(converted[0][0])) as first:
            self.assertEqual(first.n_frames, 1)
            self.assertEqual(first.getpixel((0, 0)), (255, 0, 0, 255))
        self.assertEqual(converted[1], refs[1])

    async def test_group_replacement_and_preview_do_not_cross_groups(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as root:
            plugin = main.OmniDrawPlugin.__new__(main.OmniDrawPlugin)
            plugin.data_dir = root
            def event(group, sender):
                return types.SimpleNamespace(unified_msg_origin=f"qq:GroupMessage:{group}",
                                             get_group_id=lambda: group, get_self_id=lambda: "999", get_sender_id=lambda: sender)
            first, member, other = event("123", "1"), event("123", "2"), event("456", "1")
            first_scope, private = plugin._reference_scopes(first)
            self.assertEqual(first_scope, plugin._reference_scopes(member)[0])
            self.assertNotEqual(first_scope, plugin._reference_scopes(other)[0])
            library = main.ReferenceLibrary(root)
            library.save(first_scope, "塔菲", [("image/png", b"old"), ("image/png", b"old2")])
            library.save(private, "个人", [("image/png", b"private")])
            png = io.BytesIO()
            Image.new("RGB", (10, 10), "red").save(png, "PNG")
            library.save(first_scope, "塔菲", [("image/png", png.getvalue())])
            self.assertEqual(len(library.images(first_scope, "塔菲")), 1)
            self.assertEqual(list(plugin._reference_catalog(library, plugin._reference_scopes(member))), ["塔菲"])
            self.assertEqual(await plugin._add_named_references(other, [], {}, "塔菲"), [])
            card = main.render_reference_card(library.images(first_scope, "塔菲"))
            with Image.open(io.BytesIO(card)) as preview:
                self.assertEqual(preview.format, "PNG")
                self.assertGreater(preview.width, 248)

    async def test_page_can_preview_and_delete_only_selected_scoped_term(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = main.OmniDrawPlugin.__new__(main.OmniDrawPlugin)
            plugin.data_dir = root
            library = main.ReferenceLibrary(root)
            library.save("one", "塔菲", [("image/png", b"one")])
            library.save("two", "塔菲", [("image/png", b"two")])
            key = {"scope": "one", "name": "塔菲"}
            request = types.SimpleNamespace(args={**key, "position": "0"}, get_json=AsyncMock(return_value=key))
            with patch.object(main, "request", request), patch.object(main, "jsonify", lambda result: result):
                listing = await plugin.list_reference_terms_handler()
                self.assertEqual([entry["scope"] for entry in listing["entries"]], ["one", "two"])
                self.assertEqual((await plugin.preview_reference_term_handler())["data_url"], "data:image/png;base64,b25l")
                self.assertTrue((await plugin.delete_reference_term_handler())["success"])
                self.assertEqual((await plugin.preview_reference_term_handler())[1], 404)
                self.assertEqual((await plugin.list_reference_terms_handler())["entries"], [{"scope": "two", "name": "塔菲", "count": 1}])

    async def test_prompt_resolves_saved_images_alongside_current_images(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = main.OmniDrawPlugin.__new__(main.OmniDrawPlugin)
            plugin.data_dir = root
            event = types.SimpleNamespace(
                unified_msg_origin="qq:GroupMessage:123", get_self_id=lambda: "999", get_sender_id=lambda: "456",
            )
            library = main.ReferenceLibrary(root)
            library.save(plugin._reference_scope(event), "塔菲", [("image/png", b"taffy")])
            library.save(plugin._reference_scope(event), "塔菲猫", [("image/png", b"cat")])
            for prompt in ("塔菲", "塔菲在耕作", "画一张塔菲在耕作的图"):
                self.assertEqual(
                    await plugin._add_named_references(event, ["current.png"], {}, prompt),
                    ["current.png", "data:image/png;base64,dGFmZnk="],
                )
            self.assertEqual(
                await plugin._add_named_references(event, [], {}, "塔菲猫在耕作"),
                ["data:image/png;base64,Y2F0"],
            )
            event.get_sender_id = lambda: "other"
            self.assertEqual(await plugin._add_named_references(event, ["current.png"], {}, "塔菲"), ["current.png"])

    async def test_ascii_reference_terms_are_case_insensitive(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = main.OmniDrawPlugin.__new__(main.OmniDrawPlugin)
            plugin.data_dir = root
            event = types.SimpleNamespace(
                unified_msg_origin="qq:GroupMessage:123", get_self_id=lambda: "999", get_sender_id=lambda: "456",
            )
            library = main.ReferenceLibrary(root)
            scope = plugin._reference_scope(event)
            library.save(scope, "Caroline", [("image/png", b"first")])

            for spelling in ("Caroline", "caroline", "CAROLINE", "CaRoLiNe"):
                with self.subTest(spelling=spelling):
                    raw_refs, bindings = await plugin._add_named_references(
                        event, [], {}, f"{spelling} pushes Justine", return_bindings=True,
                    )
                    self.assertEqual(raw_refs, ["data:image/png;base64,Zmlyc3Q="])
                    self.assertEqual(bindings, [("Caroline", [1])])
                    prompt = plugin._bind_named_reference_prompt(
                        f"{spelling} pushes Justine", bindings, raw_refs, ["caroline.png"],
                    )
                    self.assertIn("【参考主体1】 pushes Justine", prompt)
                    self.assertIn("词条「Caroline」", prompt)

            library.save(scope, "caroline", [("image/png", b"replacement")])
            self.assertEqual(library.names(scope), ["caroline"])
            self.assertEqual(library.load(scope, "caroline"), ["data:image/png;base64,cmVwbGFjZW1lbnQ="])

    async def test_named_references_bind_actor_and_target_to_image_order(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = main.OmniDrawPlugin.__new__(main.OmniDrawPlugin)
            plugin.data_dir = root
            event = types.SimpleNamespace(
                unified_msg_origin="qq:GroupMessage:123", get_self_id=lambda: "999", get_sender_id=lambda: "456",
            )
            library = main.ReferenceLibrary(root)
            scope = plugin._reference_scope(event)
            library.save(scope, "卡萝莉娜", [("image/png", b"actor")])
            library.save(scope, "芮丝汀娜", [("image/png", b"target")])

            raw_refs, bindings = await plugin._add_named_references(
                event,
                ["attached.png"],
                {},
                "卡萝莉娜推倒芮丝汀娜",
                return_bindings=True,
            )
            self.assertEqual(
                raw_refs,
                ["attached.png", "data:image/png;base64,YWN0b3I=", "data:image/png;base64,dGFyZ2V0"],
            )
            self.assertEqual(bindings, [("卡萝莉娜", [2]), ("芮丝汀娜", [3])])
            prompt = plugin._bind_named_reference_prompt(
                "卡萝莉娜推倒芮丝汀娜", bindings, raw_refs, ["attached-safe.png", "actor.png", "target.png"],
            )
            self.assertIn("【参考主体1】推倒【参考主体2】", prompt)
            self.assertIn("词条「卡萝莉娜」，外观使用第 2 张参考图", prompt)
            self.assertIn("词条「芮丝汀娜」，外观使用第 3 张参考图", prompt)
            self.assertIn("区分动作发起方与承受方", prompt)

            reversed_refs, reversed_bindings = await plugin._add_named_references(
                event, [], {}, "芮丝汀娜推倒卡萝莉娜", return_bindings=True,
            )
            self.assertEqual(reversed_bindings, [("芮丝汀娜", [1]), ("卡萝莉娜", [2])])
            reversed_prompt = plugin._bind_named_reference_prompt(
                "芮丝汀娜推倒卡萝莉娜", reversed_bindings, reversed_refs, ["target.png", "actor.png"],
            )
            self.assertIn("【参考主体1】推倒【参考主体2】", reversed_prompt)
            self.assertIn("词条「芮丝汀娜」，外观使用第 1 张参考图", reversed_prompt)
            self.assertIn("词条「卡萝莉娜」，外观使用第 2 张参考图", reversed_prompt)

            with self.assertRaisesRegex(ValueError, "参考图词条未能完整绑定"):
                plugin._bind_named_reference_prompt("卡萝莉娜推倒芮丝汀娜", bindings, raw_refs, ["actor.png"])

    async def test_named_reference_roles_survive_complex_prompt_grammar(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = main.OmniDrawPlugin.__new__(main.OmniDrawPlugin)
            plugin.data_dir = root
            event = types.SimpleNamespace(
                unified_msg_origin="qq:GroupMessage:123", get_self_id=lambda: "999", get_sender_id=lambda: "456",
            )
            library = main.ReferenceLibrary(root)
            scope = plugin._reference_scope(event)
            library.save(scope, "卡萝莉娜", [("image/png", b"caroline")])
            library.save(scope, "芮丝汀娜", [("image/png", b"justine")])

            cases = {
                "卡萝莉娜被芮丝汀娜推倒在沙发上": "【参考主体1】被【参考主体2】推倒在沙发上",
                "卡萝莉娜抓住芮丝汀娜的手腕，芮丝汀娜转身推开卡萝莉娜": (
                    "【参考主体1】抓住【参考主体2】的手腕，【参考主体2】转身推开【参考主体1】"
                ),
                "先让芮丝汀娜挡在门前，再由卡萝莉娜把芮丝汀娜拉开": (
                    "先让【参考主体1】挡在门前，再由【参考主体2】把【参考主体1】拉开"
                ),
            }
            for source, rewritten in cases.items():
                with self.subTest(source=source):
                    raw_refs, bindings = await plugin._add_named_references(
                        event, ["scene.png"], {}, source, return_bindings=True,
                    )
                    prompt = plugin._bind_named_reference_prompt(
                        source, bindings, raw_refs, [f"safe-{index}.png" for index in range(len(raw_refs))],
                    )
                    self.assertIn(rewritten, prompt)
                    self.assertEqual(prompt.count("参考图词条「卡萝莉娜」"), 1)
                    self.assertEqual(prompt.count("参考图词条「芮丝汀娜」"), 1)
                    self.assertIn("同一编号在整段描述中始终代表同一主体", prompt)
                    self.assertIn("保持‘被、由、让、把’等语法关系及代词指向", prompt)

    async def test_avatars_follow_message_roles_and_ignore_quoted_mentions(self):
        plugin_type = main.OmniDrawPlugin
        plugin = plugin_type.__new__(plugin_type)
        plugin._command_prefixes = lambda: ["/"]
        actor, target = main.At("123"), main.At("456")
        actor.name = target.name = "同名"
        event = types.SimpleNamespace(
            get_self_id=lambda: "999",
            message_obj=types.SimpleNamespace(
                message=[main.At("999"), main.Plain("/画 "), actor, main.Plain("推倒"), target],
                quote=types.SimpleNamespace(message=[main.At("789")]),
            ),
        )
        command = plugin._mention_command_text(event, "画")
        self.assertRegex(command, r"【人物1】\s*推倒\s*【人物2】")
        refs = await plugin._get_event_reference_images(event, include_at_avatars=True, at_after_command="画")
        self.assertEqual(refs, [plugin._build_qq_avatar_url(uid) for uid in ("123", "456")])
        prompt = plugin._bind_avatar_prompt(event, command, refs, ["a.png", "b.png"], "画")
        self.assertIn("QQ 123），外观使用第 1 张", prompt)
        self.assertIn("QQ 456），外观使用第 2 张", prompt)
        with self.assertRaises(ValueError):
            plugin._bind_avatar_prompt(event, command, refs, ["b.png"], "画")

    async def test_persistent_reference_sets_are_scoped_and_ordered(self):
        with tempfile.TemporaryDirectory() as root:
            main.ReferenceLibrary(root).save("group:user1", "双人", [("image/png", b"a"), ("image/png", b"b")])
            restarted = main.ReferenceLibrary(root)
            self.assertEqual(restarted.names("group:user1"), ["双人"])
            self.assertEqual(restarted.load("group:user1", "双人"), ["data:image/png;base64,YQ==", "data:image/png;base64,Yg=="])
            self.assertEqual(restarted.load("group:user2", "双人"), [])
            with self.assertRaises(ValueError):
                restarted.save("group:user1", "双人", [])
            self.assertEqual(len(restarted.load("group:user1", "双人")), 2)
            self.assertTrue(restarted.delete("group:user1", "双人"))
            self.assertEqual(restarted.names("group:user1"), [])

    async def test_reference_term_limit_is_configurable_and_zero_means_unlimited(self):
        models = importlib.import_module(f"{fixtures.PACKAGE_NAME}.models")
        with tempfile.TemporaryDirectory() as root:
            library = main.ReferenceLibrary(root)
            library.save("group:limit", "Alpha", [("image/png", b"a")], max_terms=2)
            library.save("group:limit", "Beta", [("image/png", b"b")], max_terms=2)
            library.save("group:limit", "alpha", [("image/png", b"a2")], max_terms=2)
            with self.assertRaisesRegex(ValueError, "最多保存 2 个参考词条"):
                library.save("group:limit", "Gamma", [("image/png", b"c")], max_terms=2)

            for index in range(55):
                library.save("group:unlimited", f"term_{index}", [("image/png", b"x")], max_terms=0)
            self.assertEqual(len(library.names("group:unlimited")), 55)

            default_raw = {}
            default_cfg = models.PluginConfig.from_dict(default_raw, root, cleanup_persona_refs=False)
            self.assertEqual(default_cfg.max_reference_terms, 50)
            self.assertEqual(default_raw["max_reference_terms"], 50)

            zero_raw = {"max_reference_terms": 0}
            zero_cfg = models.PluginConfig.from_dict(zero_raw, root, cleanup_persona_refs=False)
            self.assertEqual(zero_cfg.max_reference_terms, 0)

            custom_raw = {"max_reference_terms": 120}
            custom_cfg = models.PluginConfig.from_dict(custom_raw, root, cleanup_persona_refs=False)
            self.assertEqual(custom_cfg.max_reference_terms, 120)

            neg_raw = {"max_reference_terms": -3}
            neg_cfg = models.PluginConfig.from_dict(neg_raw, root, cleanup_persona_refs=False)
            self.assertEqual(neg_cfg.max_reference_terms, 0)

    async def test_bot_mention_after_command_binds_bot_avatar_while_leading_wake_is_ignored(self):
        plugin = main.OmniDrawPlugin.__new__(main.OmniDrawPlugin)
        plugin._command_prefixes = lambda: ["/"]

        bot_at = main.At("1789261750")
        other_at = main.At("3353480491")
        direct_event = types.SimpleNamespace(
            get_self_id=lambda: "1789261750",
            message_obj=types.SimpleNamespace(
                message=[
                    main.Plain("/画 "),
                    bot_at,
                    main.Plain(" 抱着晓夜鸣和 "),
                    other_at,
                    main.Plain(" 喝下午茶"),
                ],
                quote=None,
            ),
        )
        direct_cmd = plugin._mention_command_text(direct_event, "画")
        self.assertRegex(direct_cmd, r"【人物1】\s*抱着晓夜鸣和\s*【人物2】\s*喝下午茶")
        direct_refs = await plugin._get_event_reference_images(direct_event, include_at_avatars=True, at_after_command="画")
        self.assertEqual(
            direct_refs,
            [plugin._build_qq_avatar_url("1789261750"), plugin._build_qq_avatar_url("3353480491")],
        )

        wake_and_self_event = types.SimpleNamespace(
            get_self_id=lambda: "1789261750",
            message_obj=types.SimpleNamespace(
                message=[
                    main.At("1789261750"),
                    main.Plain("/画 "),
                    main.At("1789261750"),
                    main.Plain(" 和 "),
                    main.At("3353480491"),
                ],
                quote=None,
            ),
        )
        wake_cmd = plugin._mention_command_text(wake_and_self_event, "画")
        self.assertRegex(wake_cmd, r"【人物1】\s*和\s*【人物2】")
        wake_refs = await plugin._get_event_reference_images(wake_and_self_event, include_at_avatars=True, at_after_command="画")
        self.assertEqual(
            wake_refs,
            [plugin._build_qq_avatar_url("1789261750"), plugin._build_qq_avatar_url("3353480491")],
        )
