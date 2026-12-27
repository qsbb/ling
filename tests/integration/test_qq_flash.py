"""QQ Flash Transfer views and sends with synthetic same-account file sets."""

import hashlib
from datetime import UTC, datetime

import pytest
from connectors.onebot.business import invoke

from ling.capabilities.qq_state import describe_review_refs, keybox
from ling.infra.models import Message
from ling.kernel.qq_native_witness import READER
from tests.integration.test_qq_qzone import NC, SL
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

SET = "hidden-set"
SHARE = "https://qfile.qq.com/q/exampleShare"
URL = "https://multimedia.qfile.qq.com/download?appid=14901&fileid=hidden-b&rkey=private"
FILES = [
    {
        "fileset_id": SET,
        "file_id": "hidden-" + i,
        "file_name": "同名.png",
        "size": 4,
        "orig_name": "不应显示",
        "download_url": URL,
    }
    for i in "ab"
]
NC_FILES = {
    "result": 0,
    "fileLists": [
        {
            "fileList": [
                {
                    "fileSetId": SET,
                    "name": f["file_name"],
                    "srvFileId": f["file_id"],
                    "fileSize": "4",
                    "saveFilePath": "/tmp/hidden",
                }
                for f in FILES
            ],
            "isEnd": True,
        }
    ],
}
DETAIL = {"fileset_id": SET, "file_list": FILES}


async def original(setup, text):
    *_, tx = setup
    async with tx() as db:
        row = await db.get(Message, SOURCE)
        row.text = text


@pytest.mark.parametrize("version", [NC, SL])
async def test_share_lookup_to_exact_item_and_link_send_with_revalidation(setup, version):
    run, c, calls, res, w, _, tx = setup
    await witnessed(setup)
    await original(setup, "请看 " + SHARE)
    sl = version == SL
    res.update(
        get_version_info=version,
        get_fileset_id={"fileset_id": SET},
        get_fileset_info=DETAIL
        if sl
        else {
            "result": 0,
            "fileSet": {
                "name": "同名.png",
                "fileSetId": SET,
                "totalFileCount": 2,
                "totalFileSize": 8,
                "shareInfo": {"extractionCode": "hidden"},
            },
        },
        get_flash_file_list=FILES if sl else NC_FILES,
        get_flash_file_url={"url": URL} if sl else {"result": 0, "transferUrl": URL},
        get_share_link=SHARE if sl else {"shareLink": SHARE, "result": 0},
        send_msg={"message_id": -8765},
    )
    with pytest.raises(ValueError):
        await invoke(c, "get_fileset_id", {"share_code": "raw"})
    r = await run("qq_get_fileset_info", {"fileset_ref": SOURCE})
    assert r["status"] == "observed" and r["data"]["entries"] == 2
    assert ("get_fileset_id", {"share_code": "exampleShare"}) in calls
    fileset = {"fileset_ref": r["data"]["fileset_ref"]}
    if not sl:
        res.update(download_fileset={"result": 0}, send_flash_msg={"errCode": 1})
        assert (await run("qq_download_fileset", fileset))["status"] == "submitted"
        assert ("download_fileset", {"fileset_id": SET}) in calls
        assert (await run("qq_send_flash_msg", fileset))["status"] == "failed"
        res["send_flash_msg"] = {"errCode": False}
        assert (await run("qq_send_flash_msg", fileset))["status"] == "unknown"
    listing = await run("qq_get_flash_file_list", fileset)
    assert "hidden" not in str([r, listing]) and "rkey" not in str(listing)
    a, b = [{"file_ref": v["file_ref"]} for v in listing["data"]["files"]]
    assert a != b
    item = await run("qq_get_flash_file_url", b)
    assert item["status"] == "observed" and "rkey" not in str(item)
    assert ("get_flash_file_url", {"fileset_id": SET, "file_index": 2 if sl else 1}) in calls
    assert (await run("qq_get_flash_file_url", b | {"file_name": "另一个"}))["status"] == "denied"
    share = await run("qq_get_share_link", fileset)
    assert SHARE not in str(share) and "hidden" not in str(share)
    send = {"resource_ref": share["data"]["link_ref"], "modality": "link"}
    async with tx() as db:
        review = await describe_review_refs(db, w, w.subject_id, send, box=keybox(c))
        assert "同名.png" in str(review) and SHARE not in str(review)
    assert (await run("qq_messages_send_attachment", send))["status"] == "succeeded"
    assert [p["message"] for a, p in calls if a == "send_msg"] == [
        [{"type": "text", "data": {"text": SHARE}}]
    ]
    res["get_fileset_id"] = {"fileset_id": "changed"}
    assert (await run("qq_messages_send_attachment", send))["status"] == "denied"
    assert len([1 for a, _ in calls if a == "send_msg"]) == 1
    async with tx() as db:
        (await db.get(Message, SOURCE)).retracted_at = datetime.now(UTC)
    res["get_fileset_id"] = {"fileset_id": SET}
    assert (await run("qq_messages_send_attachment", send))["status"] == "denied"
    assert (await run("qq_get_flash_file_list", fileset))["status"] == "denied"
    assert (await run("qq_get_flash_file_url", b))["status"] == "denied"


async def test_links_are_canonical_and_only_chosen_public_qfile_shares(snow):
    run, _, calls, *_ = snow
    await witnessed(snow)
    for text in (
        "https://example.invalid/q/other",
        SHARE + "?key=hidden",
        SHARE + " " + SHARE + "2",
        URL,
        "https://qfile.qq.com@invalid/q/test",
        "exampleShare",
    ):
        await original(snow, text)
        assert (await run("qq_get_fileset_info", {"fileset_ref": SOURCE}))["status"] == "denied"
    assert not any(a in {"get_fileset_id", "get_fileset_info"} for a, _ in calls)


async def test_owned_set_rename_delete_and_sending_zero_id_are_distinct(snow):
    run, c, calls, res, w, _, tx = snow
    res.update(
        list_filesets=[FILES[0]],
        get_fileset_info=DETAIL,
        delete_flash_file=None,
        send_flash_msg={"message_id": 0},
    )
    names = "qq_list_filesets", "qq_delete_flash_file", "qq_rename_flash_file"
    assert set(await projected(c, w, *names)) == set(names)

    async def owned():
        own = (await run("qq_list_filesets", {}))["data"]["filesets"][0]
        return {"fileset_ref": own["fileset_ref"]}

    old = await owned()
    async with tx() as db:
        review = await describe_review_refs(db, w, w.subject_id, old, box=keybox(c))
        assert "同名.png" in str(review) and "hidden" not in str(review)
    other = (await run("qq_get_fileset_info", old))["data"]
    assert (await run("qq_delete_flash_file", {"fileset_ref": other["fileset_ref"]}))[
        "status"
    ] == "denied"
    sent = await run("qq_send_flash_msg", old)
    assert sent["status"] == "submitted" and "own_message_ref" not in str(sent)
    assert ("send_flash_msg", {"user_id": 22222, "fileset_id": SET}) in calls

    def renamed(p):
        res["list_filesets"] = [FILES[0] | {"file_name": p["new_name"]}]

    res["rename_flash_file"] = renamed
    assert (await run("qq_rename_flash_file", old | {"new_name": "../test"}))["status"] == "denied"
    assert (await run("qq_rename_flash_file", old | {"new_name": "资料"}))["status"] == "succeeded"
    assert (await run("qq_delete_flash_file", old))["status"] == "denied"
    assert (await run("qq_delete_flash_file", await owned()))["status"] == "submitted"
    assert [p for a, p in calls if a == "delete_flash_file"] == [{"fileset_id": SET}]
    as_group(w)
    assert not await projected(c, w, *names)
    assert (await run("qq_list_filesets", {}))["status"] == "denied"


async def test_create_and_download_a_verified_file_without_staging_arbitrary_paths(
    snow, monkeypatch
):
    run, c, calls, res, w, _, tx = snow
    await witnessed(snow)
    res.update(
        create_flash_task={"fileset_id": SET, "task_id": SET},
        get_flash_file_list=FILES,
        download_fileset={"url": URL, "file_name": "同名.png", "file_size": 4},
    )
    args = {"files": [{"resource_ref": SOURCE, "name": "图片.png"}], "name": "图片集"}
    async with tx() as db:
        review = await describe_review_refs(
            db, w, w.subject_id, args, read_port=READER, box=keybox(c)
        )
        assert "当前会话可见" in str(review)
    r = await run("qq_create_flash_task", args)
    assert r["status"] == "submitted" and "hidden" not in str(r)
    assert (
        "create_flash_task",
        {"files": [{"file": IMAGE, "name": "图片.png"}], "name": "图片集"},
    ) in calls
    assert (
        await run(
            "qq_create_flash_task",
            {"name": "test", "files": [{"file": "/private/local", "name": "test"}]},
        )
    )["status"] == "denied"
    files = (await run("qq_get_flash_file_list", r["data"]))["data"]["files"]
    a, b = ({"file_ref": x["file_ref"]} for x in files)
    fetches = []

    async def fetch(url):
        fetches.append(url)
        return b"file", "application/octet-stream"

    monkeypatch.setattr(c, "fetch_media", fetch)
    assert (await run("qq_download_fileset", a))["status"] == "unknown"
    assert not fetches
    r = await run("qq_download_fileset", b)
    assert (
        r["status"] == "succeeded"
        and r["data"]["content_sha256"] == hashlib.sha256(b"file").hexdigest()
    )
    assert fetches == [URL] and "rkey" not in str(r)
    res["get_flash_file_list"] = FILES[::-1]
    assert (await run("qq_download_fileset", b))["status"] == "denied" and fetches == [URL]
