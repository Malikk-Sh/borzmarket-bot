"""Public behavior of ART_CODE_WB, with no Telegram or paid parser requests."""
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock

from PIL import Image

import apify_ozon
import bot
import publication_settings as settings
from card import Product
from collage import collage_heading, post_caption, post_photo
from drafts import DraftItem, DraftStore


class ChannelEditor(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "drafts.sqlite3"
        self.store = DraftStore(self.database)
        self.addCleanup(self.store.close)
        settings.init(self.store)
        with BytesIO() as data, Image.new("RGB", (240, 320), "silver") as picture:
            picture.save(data, format="JPEG")
            photo = data.getvalue()
        self.product = Product(
            "ozon", "Термокружка для долгих поездок", "https://www.ozon.ru/product/123456/",
            price=978, conditional_price=899, conditional_note="с Ozon Картой",
            price_note="по данным Apify",
        )
        self.item = DraftItem(self.product, photo)
        self.draft = self.store.create(1, 2, (self.item,) * 2)

    def test_public_and_admin_price(self):
        for count in (1, 2):
            draft = replace(self.draft, items=(self.item,) * count)
            self.assertIn("по данным Apify", post_caption(draft))
            public = post_caption(draft, public=True)
            self.assertIn("~ <b>899", public)
            self.assertIn(self.product.url, public)
            for hidden in ("Apify", "Картой", "978"):
                self.assertNotIn(hidden, public)
        normal = replace(self.item, product=replace(self.product, conditional_price=None))
        self.assertIn("~ <b>978", post_caption(replace(draft, items=(normal,)), public=True))

    def test_title_and_square_dense_collages(self):
        self.assertEqual(collage_heading(self.draft, True), "")
        heading = "Для долгих поездок за город"
        draft = replace(self.draft, heading=heading, collage_heading_override=True)
        self.assertEqual(collage_heading(draft, False), heading)
        self.assertTrue(self.store.update(draft, heading, draft.items))
        self.assertTrue(self.store.get(draft.id).collage_heading_override)
        hidden = replace(draft, heading="-")
        self.assertEqual(collage_heading(hidden, True), "")
        self.assertTrue(post_caption(hidden, public=True).startswith("1. "))
        for count in range(1, 7):
            for layout in ("auto", "alternate"):
                with self.subTest(count=count, layout=layout):
                    data = post_photo(replace(draft, items=(self.item,) * count, layout=layout))
                    expected_height = 864 if count == 3 and layout == "auto" else 1080
                    with Image.open(BytesIO(data)) as picture:
                        self.assertEqual(picture.size, (1080, expected_height))

    def test_destination_persists_and_due_queue_is_scoped(self):
        channel = settings.Channel(-1000000000001, "Тестовый канал", "example_test")
        another = -1000000000002
        due = int(time.time()) + 60
        self.assertTrue(self.store.schedule(self.draft, due, another))
        settings.switch(self.store, channel, another)
        self.assertFalse(hasattr(bot, "AUTO_POST"))
        self.assertIsNone(self.store.next_due(due + 1, channel.id))
        self.assertEqual(self.store.next_due(due + 1, another).id, self.draft.id)
        reopened = DraftStore(self.database)
        try:
            self.assertEqual(settings.load_channel(reopened, None), channel.id)
        finally:
            reopened.close()

    async def test_heading_toggle_edits_same_message(self):
        panel = settings.make_router(lambda uid: uid == 1, lambda: None, lambda _: None,
                                     lambda *_: None, ())
        handle = panel.callback_query.handlers[0].callback
        api = AsyncMock()
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=1), answer=AsyncMock(), data="pub:open",
            message=SimpleNamespace(chat=SimpleNamespace(id=2, type="private"), message_id=42),
        )

        def heading_button(markup):
            rows = [row for row in markup.inline_keyboard
                    if any((b.callback_data or "").startswith("pub:headings:") for b in row)]
            self.assertEqual([len(row) for row in rows], [1])
            return rows[0][0]

        await handle(callback, api, self.store)
        on = heading_button(api.send_message.await_args.kwargs["reply_markup"])
        self.assertEqual(on.text, "✅ Показывать название на коллажах")
        callback.data = on.callback_data
        for _ in range(2):
            await handle(callback, api, self.store)
            self.assertFalse(self.store.collage_headings_enabled())
        edited = api.edit_message_text.await_args.kwargs
        self.assertEqual(edited["message_id"], 42)
        off = heading_button(edited["reply_markup"])
        self.assertEqual(off.text, "❌ Показывать название на коллажах")
        callback.data = off.callback_data
        await handle(callback, api, self.store)
        self.assertTrue(self.store.collage_headings_enabled())
        api.send_message.assert_awaited_once()

    def test_apify_rows_are_matched_by_market_and_sku(self):
        self.assertIsNone(apify_ozon.matched_row("ozon", [{"id": 99}], "42"))
        self.assertIsNone(apify_ozon.matched_row("wb", [{"type": "review", "nmId": 42}], "42"))
        rows = [{"type": "product", "nmId": 42}, {"type": "product", "nmId": 43}]
        self.assertEqual(apify_ozon.matched_row("wb", rows, "42"), rows[0])
