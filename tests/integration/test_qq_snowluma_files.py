"""Follow a file from its native directory to review, transfer and readback."""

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

FILE = {
    "group_id": 33333,
    "file_id": "/hidden-asset",
    "file_name": "集合点.png",
    "file_size": 124,
    "busid": 102,
    "uploader": 19876,
    "modify_time": 8,
}
FOLDER = {
    "group_id": 33333,
    "folder_id": "hidden-dir",
    "folder_name": "图片",
    "total_file_count": 1,
    "last_upload_time": 1,
}
ROOT = {"files": [FILE], "folders": [FOLDER]}
EMPTY = {"files": [], "folders": []}
URL = "https://gzc-dfsdown.mail.ftn.qq.com/ftn_handler/AB1234/?fname=/hidden-asset"


async def test_visible_group_files_are_paginated_and_move_uses_bound_parent(snow):
    run, c, calls, res, w, _, tx = snow
    as_group(w)
    res["get_group_root_files"] = deepcopy(ROOT)
    first = (await run("qq_get_group_root_files", {"count": 1}))["data"]
    assert first["next_start"] == 1 and not first["files"]
    second = (await run("qq_get_group_root_files", {"start": first["next_start"]}))["data"]
    assert "hidden" not in str([first, second]) and "19876" not in str(second)
    folder = first["folders"][0]["folder_ref"]
    file = second["files"][0]["file_ref"]
    move = {"file_ref": file, "destination_folder_ref": folder}
    async with tx() as db:
        review = await describe_review_refs(db, w, w.subject_id, move, box=keybox(c))
    assert "集合点.png" in str(review) and "含 1 个文件" in str(review)
    assert (await run("qq_move_group_file", {"file_ref": file}))["status"] == "denied"
    assert (await run("qq_move_group_file", move | {"parent_directory": "/"}))["status"] == "denied"
    assert not any(a == "move_group_file" for a, _ in calls)

    def moved(p):
        res["get_group_root_files"] = {"files": [], "folders": [FOLDER]}
        res["get_group_files_by_folder"] = {"files": [FILE], "folders": []}

    res["move_group_file"] = moved
    assert (await run("qq_move_group_file", move))["status"] == "succeeded"
    assert [p for a, p in calls if a == "move_group_file"] == [
        {
            "group_id": 33333,
            "file_id": "/hidden-asset",
            "parent_directory": "/",
            "target_directory": "hidden-dir",
        }
    ]
    assert (await run("qq_delete_group_file", {"file_ref": file}))["status"] == "denied"
    sub = (await run("qq_get_group_files_by_folder", {"folder_ref": folder}))["data"]
    current = {"file_ref": sub["files"][0]["file_ref"]}

    def renamed(p):
        res["get_group_files_by_folder"] = {
            "files": [FILE | {"file_name": p["new_name"]}],
            "folders": [],
        }
        return {"ok": True}

    res["rename_group_file"] = renamed
    assert (await run("qq_rename_group_file", current | {"new_name": "../../example"}))[
        "status"
    ] == "denied"
    assert (await run("qq_rename_group_file", current | {"new_name": "新集合点.png"}))[
        "status"
    ] == "succeeded"
    assert [p["current_parent_directory"] for a, p in calls if a == "rename_group_file"] == [
        "hidden-dir"
    ]
    assert (await run("qq_delete_group_file", current))["status"] == "denied"
    assert not any(a == "delete_group_file" for a, _ in calls)


async def test_group_directory_change_and_account_rotation_before_delete(snow):
    run, _, calls, res, w, *_ = snow
    as_group(w)
    res["get_group_root_files"] = ROOT
    items = (await run("qq_get_group_root_files", {}))["data"]
    folder = {"folder_ref": items["folders"][0]["folder_ref"]}
    file = {"file_ref": items["files"][0]["file_ref"]}
    res["get_group_root_files"] = {"files": [], "folders": [FOLDER | {"total_file_count": 2}]}
    assert (await run("qq_delete_group_folder", folder))["status"] == "denied"
    res["get_group_root_files"] = ROOT
    res["rename_group_file_folder"] = None
    assert (await run("qq_rename_group_file_folder", folder | {"new_name": "资料"}))[
        "status"
    ] == "submitted"
    assert (
        "rename_group_file_folder",
        {"group_id": 33333, "folder_id": "hidden-dir", "new_folder_name": "资料"},
    ) in calls
    res["trans_group_file"] = {"ok": True}
    assert (await run("qq_trans_group_file", file))["status"] == "submitted"

    def rotation(p):
        res["get_login_info"] = {"user_id": 77777}
        return ROOT

    res["get_group_root_files"] = rotation
    assert (await run("qq_delete_group_file", file))["status"] == "denied"
    assert not any(a.startswith("delete_group_") for a, _ in calls)


async def test_group_files_refuse_cross_group_malformed_data_and_wrong_download(snow):
    run, c, calls, res, w, *_ = snow
    res.update(
        get_group_list=[{"group_id": n, "group_name": "同名"} for n in [33333, 44444]],
        get_group_root_files=ROOT,
    )
    one, two = [
        {"group_ref": x["group_id_ref"]} for x in (await run("qq_get_group_list", {}))["data"]
    ]
    assert (await run("qq_get_group_root_files", {}))["status"] == "denied"
    assert (await run("qq_get_group_root_files", two))["status"] == "unknown"
    listing = (await run("qq_get_group_root_files", one))["data"]
    file = {"file_ref": listing["files"][0]["file_ref"]}
    assert (await run("qq_delete_group_file", two | file))["status"] == "denied"
    assert not any(a == "delete_group_file" for a, _ in calls)
    for url in [
        URL + "-other",
        "http://127.0.0.1/file",
        URL.replace("qq.com", "qq.com.example.org"),
    ]:
        res["get_group_file_url"] = {"url": url}
        assert (await run("qq_get_group_file_url", one | file))["status"] == "unknown"
    res["get_group_file_url"] = {"url": URL}
    r = await run("qq_get_group_file_url", one | file)
    assert r["data"]["resource_ref"].startswith("qr_") and "hidden" not in str(r)
    assert (
        "get_group_file_url",
        {"file_id": "/hidden-asset", "busid": 102, "group_id": 33333},
    ) in calls
    res["upload_private_file"] = {"file_id": "hidden-fwd"}
    assert (await run("qq_upload_private_file", r["data"] | {"name": "集合点.png"}))[
        "status"
    ] == "submitted"
    assert ("upload_private_file", {"user_id": 22222, "file": URL, "name": "集合点.png"}) in calls
    assert "qq_upload_private_file" in await projected(c, w, "qq_upload_private_file")
    as_group(w)
    assert not await projected(c, w, "qq_upload_private_file")


async def test_uploads_use_current_assets_and_native_receipts_only(snow):
    run, _, calls, res, w, *_ = snow
    await witnessed(snow)
    upload = {"resource_ref": SOURCE, "name": "集合点.png"}
    res["upload_private_file"] = {"file_id": "hidden-issued"}
    r = await run("qq_upload_private_file", upload)
    assert r["status"] == "submitted" and "hidden-issued" not in str(r)
    assert ("upload_private_file", {"user_id": 22222, "file": IMAGE, "name": "集合点.png"}) in calls
    assert (await run("qq_upload_private_file", upload | {"resource_ref": "file:///example"}))[
        "status"
    ] == "denied"
    res.update(
        get_group_list=[{"group_id": 33333, "group_name": "示例群"}],
        get_group_root_files=ROOT,
        upload_group_file={"file_id": "/hidden-asset"},
    )
    group = {"group_ref": (await run("qq_get_group_list", {}))["data"][0]["group_id_ref"]}
    assert (await run("qq_upload_group_file", group | upload))["status"] == "succeeded"
    assert (
        "upload_group_file",
        {"group_id": 33333, "file": IMAGE, "name": "集合点.png", "folder_id": "/"},
    ) in calls
    res["upload_group_file"] = {"file_id": "/elsewhere"}
    assert (await run("qq_upload_group_file", group | upload))["status"] == "submitted"
    res["create_group_file_folder"] = {
        "result": {"retCode": 0},
        "groupItem": {"folderInfo": {"folderId": "hidden-dir", "folderName": "图片"}},
    }
    assert (await run("qq_create_group_file_folder", group | {"name": "图片"}))[
        "status"
    ] == "succeeded"
    res["create_group_file_folder"]["result"]["retCode"] = 1
    assert (await run("qq_create_group_file_folder", group | {"name": "图片"}))[
        "status"
    ] == "unknown"
