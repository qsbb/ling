"""Album navigation, native media targets and effect-specific evidence."""

from copy import deepcopy

from ling.capabilities.qq_state import describe_review_refs, keybox
from tests.integration.test_qq_snowluma_execution import (
    IMAGE,
    SOURCE,
    as_group,
    projected,
    witnessed,
)
from tests.integration.test_qq_snowluma_execution import (
    setup as setup,
)
from tests.integration.test_qq_snowluma_execution import (
    snow as snow,
)

ALBUMS = {
    "album_list": [
        {"album_id": ident, "name": "活动", "owner": "hidden-name", "upload_number": "2"}
        for ident in ("hidden-a", "hidden-b")
    ],
    "attach_info": "hidden-page",
    "has_more": True,
}
PIC = {
    "image": {"name": "晚霞", "lloc": "hidden-picture", "defaultUrl": {"url": IMAGE}},
    "batchId": "123456789012345678",
    "uploadTime": "120",
}
VIDEO = {
    "video": {
        "id": "hidden-video",
        "cover": {"lloc": "hidden-cover", "name": "河边"},
        "url": "https://localhost/video.mp4",
    },
    "batchId": "2",
}
MEDIA = {
    "mediaList": [PIC, VIDEO, {"image": {"lloc": "hidden-no-batch"}}, {}],
    "nextAttachInfo": "hidden-next",
}


async def browse(snow):
    run, _, _, res, w, *_ = snow
    as_group(w)
    res.update(get_qun_album_list=deepcopy(ALBUMS), get_group_album_media_list=deepcopy(MEDIA))
    albums = (await run("qq_get_qun_album_list", {}))["data"]
    first, second = [{"album_ref": a["album_ref"]} for a in albums["albums"]]
    media = (await run("qq_get_group_album_media_list", first))["data"]
    assert "hidden" not in str([albums, media]) and "https" not in str(media)
    return albums, first, second, media


async def test_album_paging_binds_group_album_and_media_separately(snow):
    run, c, calls, res, w, _, tx = snow
    albums, first, second, media = await browse(snow)
    assert first != second
    assert media["incomplete"] and [x["kind"] for x in media["media"]] == [
        "image",
        "video",
        "image",
    ]
    assert media["media"][0]["resource_ref"] and "resource_ref" not in media["media"][1]
    assert not media["media"][2]["can_react"]
    for ref, album in ((albums["cursor_ref"], first), (media["cursor_ref"], second)):
        assert (await run("qq_get_group_album_media_list", album | {"cursor_ref": ref}))[
            "status"
        ] == "denied"
    res["get_group_album_media_list"] = {"mediaList": [], "nextAttachInfo": ""}
    more = await run("qq_get_group_album_media_list", first | {"cursor_ref": media["cursor_ref"]})
    assert more["status"] == "observed" and "cursor_ref" not in more["data"]
    assert (
        "get_group_album_media_list",
        {"group_id": 33333, "album_id": "hidden-a", "attach_info": "hidden-next"},
    ) in calls
    res["get_qun_album_list"] = {"album_list": [], "has_more": False, "attach_info": ""}
    assert (await run("qq_get_qun_album_list", {"cursor_ref": albums["cursor_ref"]}))["data"] == {
        "albums": []
    }
    async with tx() as db:
        review = await describe_review_refs(
            db,
            w,
            w.subject_id,
            first | {"media_ref": media["media"][0]["media_ref"]},
            box=keybox(c),
        )
    assert "晚霞" in str(review) and "活动" in str(review) and "hidden" not in str(review)


async def test_album_like_comment_and_delete_use_the_selected_original(snow):
    run, c, calls, res, w, *_ = snow
    _, first, _, media = await browse(snow)
    photo, video, no_batch = [{"media_ref": item["media_ref"]} for item in media["media"]]
    spec = (await projected(c, w, "qq_set_group_album_media_like"))["qq_set_group_album_media_like"]
    assert set(spec["properties"]) == {"media_ref", "group_ref"}
    for args in (photo | first, no_batch, photo | {"lloc": "guess"}):
        assert (await run("qq_set_group_album_media_like", args))["status"] == "denied"
    res["set_group_album_media_like"] = {"status": 0}
    assert (await run("qq_set_group_album_media_like", photo))["status"] == "submitted"
    assert [p for a, p in calls if a == "set_group_album_media_like"] == [
        {
            "group_id": 33333,
            "album_id": "hidden-a",
            "lloc": "hidden-picture",
            "batch_id": PIC["batchId"],
        }
    ]
    res["cancel_group_album_media_like"] = {"status": 0}
    assert (await run("qq_cancel_group_album_media_like", photo))["status"] == "unknown"
    res["cancel_group_album_media_like"] = {"status": 1}
    assert (await run("qq_cancel_group_album_media_like", photo))["status"] == "submitted"

    comment = {
        "id": "hidden-result",
        "user": {"uin": "11111"},
        "content": [{"content": "晚霞真漂亮"}],
        "clientKey": "hidden-key",
    }
    res["do_group_album_comment"] = comment
    reply = video | {"content": "晚霞真漂亮"}
    result = await run("qq_do_group_album_comment", reply)
    assert result["status"] == "succeeded" and "hidden" not in str(result)
    assert (
        "do_group_album_comment",
        {
            "group_id": 33333,
            "album_id": "hidden-a",
            "lloc": "hidden-video",
            "content": "晚霞真漂亮",
        },
    ) in calls
    comment["user"]["uin"] = "22222"
    assert (await run("qq_do_group_album_comment", reply))["status"] == "unknown"
    res["get_group_album_media_list"]["mediaList"] = [VIDEO | {"batchId": "3"}]
    assert (await run("qq_del_group_album_media", video))["status"] == "denied"
    res.update(get_group_album_media_list=MEDIA, del_group_album_media={"success": True})
    assert (await run("qq_del_group_album_media", video))["status"] == "submitted"
    assert [p for a, p in calls if a == "del_group_album_media"] == [
        {"group_id": 33333, "album_id": "hidden-a", "lloc": "hidden-video"}
    ]


async def test_album_upload_uses_the_observed_name_and_refuses_replacement(snow):
    run, _, calls, res, w, *_ = snow
    await witnessed(snow)
    res.update(
        get_group_list=[{"group_id": 33333, "group_name": "示例群"}],
        get_qun_album_list=deepcopy(ALBUMS),
        upload_image_to_qun_album=None,
    )
    group = {"group_ref": (await run("qq_get_group_list", {}))["data"][0]["group_id_ref"]}
    album = (await run("qq_get_qun_album_list", group))["data"]["albums"][1]
    upload = group | {"album_ref": album["album_ref"], "resource_ref": SOURCE}
    assert (await run("qq_upload_image_to_qun_album", upload | {"album_name": "冒充"}))[
        "status"
    ] == "denied"
    assert (await run("qq_upload_image_to_qun_album", upload))["status"] == "submitted"
    res["get_qun_album_list"]["album_list"][1]["name"] = "改名了"
    assert (await run("qq_upload_image_to_qun_album", upload))["status"] == "denied"
    assert [p for a, p in calls if a == "upload_image_to_qun_album"] == [
        {"group_id": 33333, "album_id": "hidden-b", "album_name": "活动", "file": IMAGE}
    ]
