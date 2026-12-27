from connectors.onebot.message import parse_message, source_links


def test_link_ends_before_a_real_attachment_but_keeps_authored_brackets():
    url = "https://events.example.test/items[image]"
    for raw in (
        [{"type": "text", "data": {"text": url}}, {"type": "image", "data": {"file": "photo.png"}}],
        url + "[CQ:image,file=photo.png]",
    ):
        parsed = parse_message(raw)
        link, = parsed.link_items()
        assert source_links(parsed.text)[link.file_id][0] == url
        assert parsed.text.endswith(" [image]")
        assert [a.kind for a in parsed.attachments] == ["image"]


def test_file_and_folder_are_metadata_not_media_or_text():
    p = parse_message(
        [
            {
                "type": "file",
                "data": {"file": "notes.md", "file_id": "abc-123", "file_size": "2048"},
            },
            {"type": "onlinefile", "data": {"fileName": "folder", "fileSize": 0, "isDir": True}},
        ]
    )
    assert p.media_refs == [] and p.parts == []
    assert p.text == "[file][file]"
    assert [(a.kind, a.display_name, a.size_bytes) for a in p.attachments] == [
        ("file", "notes.md", 2048),
        ("onlinefile", "folder", 0),
    ]
    assert p.attachments[0].file_id == "abc-123" and p.attachments[1].is_dir


def test_equivalent_market_emoji_and_no_heuristic_for_gif():
    data = {
        "file": "g.gif",
        "url": "https://m.example.test/g.gif",
        "emoji_id": "12",
        "emoji_package_id": 78,
        "summary": "[打call]",
        "key": "opaque",
    }
    regular = parse_message([{"type": "image", "data": data}])
    native = parse_message([{"type": "mface", "data": dict(data, emoji_package_id="78")}])
    a, b = regular.attachments[0], native.attachments[0]
    assert (a.kind, a.display_name, a.sticker) == (b.kind, b.display_name, b.sticker)
    assert a.kind == "emoji" and a.sticker.source == "market" and a.display_name == "打call"
    assert regular.text == "[image]" and native.text == "[表情包]"
    assert regular.display_text == native.display_text == "[表情包：打call]"
    for subtype in (1, "1"):
        fav = parse_message(
            [
                {
                    "type": "image",
                    "data": {"file": "f.gif", "sub_type": subtype, "summary": "[动画表情]"},
                }
            ]
        )
        assert fav.display_text == "[表情包]" and fav.attachments[0].sticker.name_generic
        assert fav.attachments[0].sticker.source == "favorite"
    assert (
        parse_message([{"type": "image", "data": {"file": "f.gif"}}]).attachments[0].kind == "image"
    )
    native = parse_message([{"type": "face", "data": {"id": 12}}])
    assert len(native.attachments) == 1
    assert native.attachments[0].segment_type == "face"
    assert native.attachments[0].element_id == "12" and native.attachments[0].sticker is None


def test_native_image_and_record_cache_keys_are_not_paths_or_addresses():
    for kind in ("image", "record", "voice"):
        for key in ("abc123.png", "cache_voice-1.amr", "token_55="):
            item, = parse_message([{"type": kind,"data": {"file":key}}]).attachments
            assert item.file_id == key
        for unsafe in ("../name", "/tmp/secret", "file:///abc", "base64://abc", "https://host", ".", "abc\n", "x"*513):
            item, = parse_message([{"type":kind,"data":{"file":unsafe}}]).attachments
            assert item.file_id is None
