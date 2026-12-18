"""v5 → v6 图文档迁移脚本：单 root 直迁、多 root 自动拆分、幂等与写盘守门。

v6 运行时只接受单 root（``root_token_id``）文档，线上 163 的旧图目录必须先由
``scripts/migrate_graphs_v5_to_v6.py`` 一次性改写。测试锁定的产品契约：

1. 停用草稿不拆分（零/多 root → ``root_token_id: 0``）；启用图单 root 直迁。
2. 启用图多 root 自动拆分：primary = 去重后最小 root，保留原 tree_id 与 default；
   副本 ``<tree_id>-r<root>`` 继承 enabled 后逐个校验，失败置 disabled 并报告
   原因（如 ``root_token_no_auto`` / ``model_not_allowed``）。
3. 默认图的 primary 校验失败必须整批中止（不能留下 disabled 的默认图）。
4. TF 未配置时 CLI 硬失败（return 2），必须显式 ``--assume-valid`` +
   ``--token-root-map`` 才能离线迁移。
5. 幂等、写盘原子替换、绝不覆盖非本次来源的既有目标；迁移结果必须能被 v6
   文档解析器逐份接受。

``scripts/`` 不是 Python 包：这里把脚本目录加入 ``sys.path``，再按 brief 的
``import migrate_graphs_v5_to_v6 as mig`` 导入（与其它迁移脚本的测试不同，
本任务直接测纯函数 ``plan_migration`` 与 ``main``）。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from router.routing.document import VERSION, parse_graph_document

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import migrate_graphs_v5_to_v6 as mig  # noqa: E402  (scripts/ 不是包，先补 sys.path)


# --------------------------------------------------------------------------- #
# brief 规定的六个契约测试（v5 文档搭建沿用 tests/test_migrate_v4_v5.py）
# --------------------------------------------------------------------------- #
def _v5(tree_id, *, token_ids, enabled=False, default=False):
    return {"kind": "sr-routing-graph", "version": 5, "name": tree_id,
            "description": "", "token_ids": token_ids, "enabled": enabled,
            "default": default, "timezone": "Asia/Shanghai",
            "sticky": {"enabled": False, "ttl_seconds": 1800},
            "root": {"id": "root", "type": "graph", "nodes": [], "edges": []},
            "backends": {"providers": [], "models": []}, "jev": None,
            "jev_window": {"input_tokens": 2048, "context_tokens": 4096},
            "time_periods": []}


CATALOG = [
    {"id": 2, "name": "routepilot-jev", "token_type": 0, "parent_id": 0, "status": 1},
    {"id": 3, "name": "jev", "token_type": 3, "parent_id": 0, "status": 1},
    {"id": 5, "name": "system_default", "token_type": 0, "parent_id": 0, "status": 1},
]


def test_single_root_enabled_graph_migrates_directly():
    docs = {"case-default": _v5("case-default", token_ids=[5], enabled=True, default=True)}
    report = mig.plan_migration(
        docs, token_root_map={}, catalog=CATALOG,
        root_models={5: (["d1-2b", "qwen3.8-27b"], True)})
    assert report["documents"]["case-default"]["root_token_id"] == 5
    assert report["documents"]["case-default"]["version"] == 6


def test_multi_root_enabled_graph_auto_splits():
    docs = {"case-grid": _v5("case-grid", token_ids=[2, 3], enabled=True)}
    report = mig.plan_migration(
        docs, token_root_map={}, catalog=CATALOG,
        root_models={2: (["deepseek-v4.1-flash", "qwen3.8-27b"], True),
                     3: (["d1-2b"], False)})
    primary = report["documents"]["case-grid"]
    copy = report["documents"]["case-grid-r3"]
    assert primary["root_token_id"] == 2 and primary["enabled"] is True
    assert copy["root_token_id"] == 3 and copy["enabled"] is False
    assert any(item["code"] == "root_token_no_auto" for item in copy["issues"])
    assert report["deleted"] == ["case-grid"]   # 原 v5 文档删除（由主流程写盘阶段执行）


def test_multi_root_draft_collapses_to_zero():
    docs = {"draft": _v5("draft", token_ids=[2, 3], enabled=False)}
    report = mig.plan_migration(
        docs, token_root_map={}, catalog=CATALOG,
        root_models={2: ([], True), 3: ([], False)})
    assert report["documents"]["draft"]["root_token_id"] == 0


def test_primary_failure_on_default_graph_aborts():
    docs = {"case-default": _v5("case-default", token_ids=[3, 5], enabled=True, default=True)}
    report = mig.plan_migration(
        docs, token_root_map={}, catalog=CATALOG,
        root_models={3: ([], False), 5: ([], True)})
    # primary root = 3（最小）且校验失败（无 auto）而原图是默认图 → abort
    assert report["aborted"] == "case-default"


def test_token_root_map_resolves_roots_offline():
    docs = {"grid": _v5("grid", token_ids=[7], enabled=True)}
    report = mig.plan_migration(
        docs, token_root_map={"7": 2}, catalog=CATALOG, root_models=None)
    assert report["documents"]["grid"]["root_token_id"] == 2


def test_v6_and_split_target_idempotency():
    docs = {"case-grid": _v5("case-grid", token_ids=[2, 3], enabled=True)}
    first = mig.plan_migration(docs, token_root_map={}, catalog=CATALOG,
                               root_models={2: ([], True), 3: ([], False)})
    second = mig.plan_migration(first["documents"], token_root_map={},
                                catalog=CATALOG,
                                root_models={2: ([], True), 3: ([], False)})
    assert second["skipped"] == ["case-grid", "case-grid-r3"]  # 已是 v6，幂等跳过


# --------------------------------------------------------------------------- #
# 规划层补充契约：deleted 只含拆分源；plan 文档不带外部 id；模型校验
# --------------------------------------------------------------------------- #
def test_single_root_and_draft_documents_are_not_deleted_sources():
    docs = {
        "case-default": _v5("case-default", token_ids=[5], enabled=True, default=True),
        "draft-single": _v5("draft-single", token_ids=[5], enabled=False),
        "draft-empty": _v5("draft-empty", token_ids=[], enabled=False),
        "draft-multi": _v5("draft-multi", token_ids=[2, 3], enabled=False),
    }
    report = mig.plan_migration(
        docs, token_root_map={}, catalog=CATALOG,
        root_models={2: ([], True), 3: ([], False), 5: ([], True)})
    assert report["deleted"] == []          # 只有多 root 拆分才删除源文档
    assert report["aborted"] == ""
    assert report["documents"]["draft-single"]["root_token_id"] == 5
    assert report["documents"]["draft-empty"]["root_token_id"] == 0
    assert report["documents"]["draft-multi"]["root_token_id"] == 0
    assert any(item["code"] == "draft_multi_root" for item in report["report"])


def test_plan_documents_drop_external_id_and_token_ids():
    docs = {"case-grid": _v5("case-grid", token_ids=[2, 3], enabled=True)}
    docs["case-grid"]["id"] = "case-grid"   # 旧导出/信封可能残留外部 id
    report = mig.plan_migration(
        docs, token_root_map={}, catalog=CATALOG,
        root_models={2: ([], True), 3: ([], False)})
    for document in report["documents"].values():
        assert "id" not in document
        assert "token_ids" not in document
        assert document["version"] == 6


def test_model_outside_root_models_is_reported_but_jev_model_is_exempt():
    document = _v5("graph", token_ids=[5], enabled=True)
    document["root"] = {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target", "type": "target", "priority": 1,
             "models": [{"model": "not-allowed", "reasoning": None}]},
        ],
        "edges": [],
    }
    document["backends"] = {
        "providers": [],
        "models": [{"id": "not-allowed", "upstream": "not-allowed",
                    "provider": "gateway", "profile": {}}],
    }
    document["jev"] = {"model": "jev-service-model"}
    report = mig.plan_migration(
        {"graph": document}, token_root_map={}, catalog=CATALOG,
        root_models={5: (["qwen3.8-27b"], True)})
    migrated = report["documents"]["graph"]
    assert migrated["enabled"] is False
    codes = [issue["code"] for issue in migrated["issues"]]
    assert codes == ["model_not_allowed"]
    assert migrated["issues"][0]["model"] == "not-allowed"


def test_split_target_id_collision_is_rejected():
    docs = {
        "grid": _v5("grid", token_ids=[2, 3], enabled=True),
        "grid-r3": _v5("grid-r3", token_ids=[5], enabled=False),
    }
    with pytest.raises(mig.MigrationError):
        mig.plan_migration(
            docs, token_root_map={}, catalog=CATALOG,
            root_models={2: ([], True), 3: ([], False), 5: ([], True)})


# --------------------------------------------------------------------------- #
# CLI 端到端：163 风格的 4 份 v5 文档 → v6（脚本按设计冻结在 v6 输出；
# 当前内核的版本门已是 v7，解析器只接受 v7 文档，见 _assert_migrated_document_parses）
# --------------------------------------------------------------------------- #
#: CLI 端到端测试用的四份代表性 v5 文档（tree_id 顺序与原企业实现一致）。
#: 开源基线没有企业 configs/cases/ 的案例 fixture（case-default/grid/difficulty/
#: t2i 不在开源仓，且 configs/** 属 Task 11 边界），故改为自包含 fixture：
#: tests/fixtures/migration/v5-<tree>.json。其内容以企业基线（$ENTERPRISE）对应
#: case 文件的真实 v7 内容为底本，按原测试逻辑退化为线上 163 的 v5 文档形状
#: （pop root_token_id、version=5、按树写入 token_ids/enabled/default），因此
#: 迁移会对其做真实结构变换（多 root 拆分、root_token_id 落位、去 token_ids），
#: 不是空壳。偏差说明见 task-10-report.md。
LIVE_LIKE_TREE_IDS = ("case-default", "case-grid", "case-difficulty", "case-t2i")


def _live_like_documents():
    """读取自包含的四份 v5 fixture（tests/fixtures/migration/v5-<tree>.json）。"""
    documents = {}
    for tree_id in LIVE_LIKE_TREE_IDS:
        source = (REPO_ROOT / "tests" / "fixtures" / "migration"
                  / f"v5-{tree_id}.json")
        documents[tree_id] = json.loads(source.read_text(encoding="utf-8"))
    return documents


def _document_models(document):
    models = set()
    nodes = document["root"]["nodes"]
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != "target":
            continue
        for slot in node.get("models") or []:
            if isinstance(slot, dict) and isinstance(slot.get("model"), str):
                models.add(slot["model"])
    for entry in document["backends"]["models"]:
        models.add(entry["id"])
    return sorted(models)


def _live_like_root_models():
    documents = _live_like_documents()
    return {
        2: (_document_models(documents["case-grid"]), True),
        3: (["d1-2b"], False),
        5: (_document_models(documents["case-default"]), True),
    }


def _write_directory(directory, documents):
    for tree_id, document in documents.items():
        (directory / f"{tree_id}.json").write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")


def _read_directory(directory):
    return {path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(directory.glob("*.json"))}


def _patch_tf(monkeypatch, root_models):
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-secret")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", "18")
    monkeypatch.setattr(mig, "fetch_token_catalog", lambda: CATALOG)
    monkeypatch.setattr(mig, "fetch_root_models",
                        lambda root: root_models.get(root))


def _assert_migrated_document_parses(tree_id, document):
    """迁移脚本的结构必须能被当前内核接受（脚本输出仍是 v6，见下方说明）。

    ``migrate_graphs_v5_to_v6.py`` 按设计冻结在 v6 输出（v6→v7 迁移是后续任务），
    而当前 ``parse_graph_document`` 的版本门已是 v7、拒收 v6 文档。这里只把
    ``version`` 提升到当前 ``VERSION`` 再走严格解析器，校验节点/边/运行字段结构；
    调用方仍然断言脚本写盘产物 ``version == 6``。
    """
    # 注意：冻结的 v5→v6 脚本按设计仍只输出 v6 文档（v6→v7 是独立的一次性迁移）。
    # 线上部署它的产物时必须再跑 ``scripts/migrate_graphs_v6_to_v7.py``；这里把
    # version 临时抬到当前 ``VERSION`` 仅用于结构校验，不代表产物已经是 v7。
    probe = dict(document, version=VERSION)
    tree = parse_graph_document(
        json.dumps(probe, ensure_ascii=False).encode("utf-8"),
        tree_id=tree_id, updated_at="2026-11-28T00:00:00+00:00",
        document_sha256="0" * 64)
    assert tree.id == tree_id


def test_apply_rewrites_live_like_directory_and_is_idempotent(tmp_path, monkeypatch):
    _write_directory(tmp_path, _live_like_documents())
    _patch_tf(monkeypatch, _live_like_root_models())

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 0
    files = _read_directory(tmp_path)
    assert set(files) == {"case-default", "case-grid", "case-grid-r3",
                          "case-difficulty", "case-t2i"}
    assert files["case-default"]["root_token_id"] == 5
    assert files["case-default"]["enabled"] is True and files["case-default"]["default"] is True
    primary = files["case-grid"]
    copy = files["case-grid-r3"]
    assert primary["root_token_id"] == 2 and primary["enabled"] is True
    assert primary["default"] is False
    assert copy["root_token_id"] == 3
    assert copy["enabled"] is False and copy["default"] is False
    assert files["case-difficulty"]["root_token_id"] == 0
    assert files["case-t2i"]["root_token_id"] == 0
    for tree_id, document in files.items():
        assert document["version"] == 6
        assert "token_ids" not in document
        assert "id" not in document
        assert "issues" not in document           # 规划期报告字段不写盘
        _assert_migrated_document_parses(tree_id, document)

    before = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 0
    after = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    assert after == before, "第二次运行改写了已经迁移好的目录"


@pytest.mark.skipif(os.name != "posix", reason="POSIX 权限位在非 POSIX 平台无意义")
def test_apply_preserves_source_mode_and_creates_readable_copies(tmp_path, monkeypatch):
    """mkstemp 默认 0600；写盘必须保留源 mode、新副本 0644（core 可能是别的 UID）。"""
    _write_directory(tmp_path, _live_like_documents())
    for path in tmp_path.glob("*.json"):
        os.chmod(path, 0o640)
    _patch_tf(monkeypatch, _live_like_root_models())

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 0

    for tree_id in ("case-default", "case-grid", "case-difficulty", "case-t2i"):
        mode = (tmp_path / f"{tree_id}.json").stat().st_mode & 0o777
        assert mode == 0o640, f"{tree_id}.json 原地升级丢了源文件权限：{oct(mode)}"
    copy_mode = (tmp_path / "case-grid-r3.json").stat().st_mode & 0o777
    assert copy_mode == 0o644, f"新副本权限应是 0644（实际 {oct(copy_mode)}）"
    assert copy_mode & 0o444 == 0o444, "新副本必须 owner/group/other 可读"


def test_dry_run_validates_output_documents_like_apply(tmp_path, monkeypatch, capsys):
    documents = _live_like_documents()
    del documents["case-grid"]["root"]        # plan 能跑，但输出缺 v6 必填字段
    _write_directory(tmp_path, documents)
    _patch_tf(monkeypatch, _live_like_root_models())
    before = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}

    # dry-run 不能返回 0 而 --apply 到写盘阶段才发现文档不合法：两边同一套校验
    assert mig.main(["--graphs-dir", str(tmp_path)]) == 2
    assert "缺少字段" in capsys.readouterr().err
    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 2
    after = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    assert after == before


def test_write_failure_reports_partial_apply(tmp_path, monkeypatch, capsys):
    _write_directory(tmp_path, _live_like_documents())
    _patch_tf(monkeypatch, _live_like_root_models())

    def broken_write(path, content, mode):
        raise OSError("disk full")

    monkeypatch.setattr(mig, "_write_atomic", broken_write)
    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 2
    error = capsys.readouterr().err
    # 逐文件原子：失败信息必须点出文件，且不能说「未写盘」
    assert "部分文件已落盘" in error
    assert "disk full" in error
    assert "case-grid-r3.json" in error
    assert "未写盘" not in error


def test_dry_run_leaves_the_directory_untouched(tmp_path, monkeypatch, capsys):
    _write_directory(tmp_path, _live_like_documents())
    before = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    _patch_tf(monkeypatch, _live_like_root_models())

    assert mig.main(["--graphs-dir", str(tmp_path)]) == 0
    after = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    assert after == before
    assert "dry-run" in capsys.readouterr().err


def test_offline_cli_requires_map_and_assume_valid(tmp_path, monkeypatch, capsys):
    _write_directory(tmp_path, _live_like_documents())
    for name in ("ROUTER_TOKEN_FACTORY_BASE_URL", "ROUTER_TOKEN_FACTORY_ADMIN_TOKEN",
                 "ROUTER_TOKEN_FACTORY_ADMIN_USER_ID"):
        monkeypatch.delenv(name, raising=False)

    assert mig.main(["--graphs-dir", str(tmp_path)]) == 2
    assert "TF 未配置" in capsys.readouterr().err

    assert mig.main(["--graphs-dir", str(tmp_path), "--assume-valid"]) == 2
    assert "--token-root-map" in capsys.readouterr().err

    partial = json.dumps({"2": 2, "3": 3})
    assert mig.main(["--graphs-dir", str(tmp_path), "--assume-valid",
                     "--token-root-map", partial]) == 2
    assert "5" in capsys.readouterr().err

    full = json.dumps({"2": 2, "3": 3, "5": 5})
    assert mig.main(["--graphs-dir", str(tmp_path), "--assume-valid",
                     "--token-root-map", full, "--apply"]) == 0
    files = _read_directory(tmp_path)
    assert files["case-default"]["root_token_id"] == 5
    assert files["case-grid"]["root_token_id"] == 2
    assert files["case-grid-r3"]["root_token_id"] == 3
    # 离线未校验：副本保持继承的 enabled（spec §10.1「所有拆分副本保持原 enabled」）
    assert files["case-grid-r3"]["enabled"] is True
    for document in files.values():
        assert document["version"] == 6


def test_conflicting_existing_split_target_aborts_without_writing(tmp_path, monkeypatch):
    _write_directory(tmp_path, _live_like_documents())
    _patch_tf(monkeypatch, _live_like_root_models())
    conflicting = _v5("case-grid-r3", token_ids=[5], enabled=False)
    conflicting["version"] = 6
    conflicting.pop("token_ids")
    conflicting["root_token_id"] = 5
    conflicting["name"] = "别人写好的一张图"
    (tmp_path / "case-grid-r3.json").write_text(
        json.dumps(conflicting, ensure_ascii=False), encoding="utf-8")
    before = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 2
    after = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    assert after == before, "冲突中止时已经写了部分文件"
    assert _read_directory(tmp_path)["case-grid"]["version"] == 5


def test_invalid_default_primary_aborts_before_writing(tmp_path, monkeypatch, capsys):
    default_graph = _v5("case-default", token_ids=[3, 5], enabled=True, default=True)
    _write_directory(tmp_path, {"case-default": default_graph})
    _patch_tf(monkeypatch, {3: ([], False), 5: ([], True)})

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 1
    assert "中止" in capsys.readouterr().err
    assert _read_directory(tmp_path)["case-default"]["version"] == 5


def test_cross_graph_root_conflict_aborts_before_writing(tmp_path, monkeypatch):
    catalog = CATALOG + [
        {"id": 9, "name": "sub-of-5", "token_type": 0, "parent_id": 5, "status": 1},
    ]
    monkeypatch.setattr(mig, "fetch_token_catalog", lambda: catalog)
    monkeypatch.setattr(mig, "fetch_root_models",
                        lambda root: {5: (["d1-2b"], True)}.get(root))
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-secret")
    documents = {
        "default": _v5("default", token_ids=[5], enabled=True, default=True),
        "child": _v5("child", token_ids=[9], enabled=True),
    }
    _write_directory(tmp_path, documents)

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 2
    assert _read_directory(tmp_path)["default"]["version"] == 5


def test_recovered_partial_split_rerun_finishes_without_rewriting_copy(tmp_path, monkeypatch):
    """模拟「副本已写、primary 未写」的崩溃窗口：重跑应补完 primary 且不动副本。"""
    _write_directory(tmp_path, _live_like_documents())
    _patch_tf(monkeypatch, _live_like_root_models())
    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 0
    migrated_copy = (tmp_path / "case-grid-r3.json").read_bytes()
    # 回退成「primary 还是 v5、副本已是 v6」的中途状态
    (tmp_path / "case-grid.json").write_text(
        json.dumps(_live_like_documents()["case-grid"], ensure_ascii=False),
        encoding="utf-8")

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 0
    assert (tmp_path / "case-grid-r3.json").read_bytes() == migrated_copy
    assert _read_directory(tmp_path)["case-grid"]["version"] == 6


# --------------------------------------------------------------------------- #
# 停用草稿绑定的令牌可能已被删除/过期：只解析 root，不取 key、不校验
# --------------------------------------------------------------------------- #
def _patch_tf_fetch(monkeypatch, fetched, root_models):
    """TF 目录固定为 CATALOG；``fetch_root_models`` 记录调用并返回给定结果。"""
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-secret")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", "18")
    monkeypatch.setattr(mig, "fetch_token_catalog", lambda: CATALOG)

    def fake_fetch(root):
        fetched.append(root)
        if root not in root_models:
            # 模拟「令牌已删除/过期」：取明文 key 的调用失败
            raise mig.MigrationError(f"token {root}: 已删除的令牌取不到 key")
        return root_models[root]

    monkeypatch.setattr(mig, "fetch_root_models", fake_fetch)


def test_disabled_draft_stale_token_does_not_block_migration(tmp_path, monkeypatch):
    """停用草稿绑定已删除令牌：草稿按 _root_of 解析 root，整批迁移不被它卡住。"""
    documents = {
        "case-default": _v5("case-default", token_ids=[5], enabled=True, default=True),
        # 令牌 7 已删除：目录里没有它，取明文 key 会失败（旧实现整批中止）
        "draft-stale": _v5("draft-stale", token_ids=[7], enabled=False),
    }
    _write_directory(tmp_path, documents)
    fetched = []
    _patch_tf_fetch(monkeypatch, fetched, {5: (["d1-2b"], True)})

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 0
    files = _read_directory(tmp_path)
    assert files["case-default"]["root_token_id"] == 5
    assert files["draft-stale"]["root_token_id"] == 7     # _root_of 回退到令牌 ID
    assert files["draft-stale"]["enabled"] is False
    assert fetched == [5], f"启用图以外的 root 不应取 /v1/models（实际 {fetched}）"


def test_disabled_draft_multi_root_report_survives_stale_tokens(tmp_path, monkeypatch, capsys):
    """多 root 停用草稿仍折叠为 0 并报告 draft_multi_root，不因取 key 失败中止。"""
    documents = {
        "case-default": _v5("case-default", token_ids=[5], enabled=True, default=True),
        "draft-multi": _v5("draft-multi", token_ids=[7, 8], enabled=False),
    }
    _write_directory(tmp_path, documents)
    fetched = []
    _patch_tf_fetch(monkeypatch, fetched, {5: (["d1-2b"], True)})

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 0
    files = _read_directory(tmp_path)
    assert files["draft-multi"]["root_token_id"] == 0
    assert fetched == [5]
    report = json.loads(capsys.readouterr().out)
    assert {"tree_id": "draft-multi", "code": "draft_multi_root",
            "roots": [7, 8]} in report["report"]


# --------------------------------------------------------------------------- #
# TF 只读客户端：管理面双头、明文 key 只在局部、模型过滤
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, *args):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_token_catalog_uses_admin_headers_and_filters(monkeypatch):
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test/")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-secret")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", "18")
    calls = []
    payload = {"data": {"items": [
        {"id": 2, "status": 1, "expired_time": -1,
         "sub_tokens": [{"id": 9, "status": 1, "expired_time": -1}]},
        {"id": 3, "status": 1, "expired_time": time.time() - 60},
        {"id": 5, "status": 0, "expired_time": -1},
        {"id": 7, "status": 1, "expired_time": None},
    ], "total": 2}}

    def fake_urlopen(request, timeout=0):
        calls.append(request)
        return _FakeResponse(payload)

    monkeypatch.setattr(mig.urllib.request, "urlopen", fake_urlopen)
    rows = mig.fetch_token_catalog()

    assert {row["id"] for row in rows} == {2, 7, 9}
    request = calls[0]
    assert request.full_url.startswith("http://tf.test/api/v1/api-gateway/token/?p=1")
    assert request.get_header("Authorization") == "Bearer admin-secret"
    assert request.get_header("New-api-user") == "18"


def test_fetch_token_catalog_paginates_until_total(monkeypatch):
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-secret")
    monkeypatch.delenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", raising=False)
    pages = {
        1: {"data": {"items": [{"id": 2, "status": 1, "expired_time": -1}],
                     "total": 2}},
        2: {"data": {"items": [{"id": 3, "status": 1, "expired_time": -1}],
                     "total": 2}},
    }
    calls = []

    def fake_urlopen(request, timeout=0):
        calls.append(request)
        page = int(request.full_url.split("p=")[1].split("&")[0])
        return _FakeResponse(pages[page])

    monkeypatch.setattr(mig.urllib.request, "urlopen", fake_urlopen)
    rows = mig.fetch_token_catalog()

    assert [row["id"] for row in rows] == [2, 3]
    assert len(calls) == 2
    assert "p=2" in calls[1].full_url
    # 未配置 admin user id 时不发 New-Api-User（该头只在 fork 要求时出现）
    assert all(request.get_header("New-api-user") is None for request in calls)


def test_fetch_token_catalog_flattens_sub_tokens_across_pages(monkeypatch):
    """正常多页目录：sub_tokens 一并展开、按页顺序扁平化。"""
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-secret")
    monkeypatch.delenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", raising=False)
    pages = {
        1: {"data": {"items": [
            {"id": 2, "status": 1, "expired_time": -1,
             "sub_tokens": [{"id": 9, "status": 1, "expired_time": -1}]},
            {"id": 3, "status": 1, "expired_time": -1},
        ], "total": 3}},
        2: {"data": {"items": [
            {"id": 5, "status": 1, "expired_time": -1,
             "sub_tokens": [{"id": 10, "status": 1, "expired_time": -1}]},
        ], "total": 3}},
    }
    calls = []

    def fake_urlopen(request, timeout=0):
        calls.append(request)
        page = int(request.full_url.split("p=")[1].split("&")[0])
        return _FakeResponse(pages[page])

    monkeypatch.setattr(mig.urllib.request, "urlopen", fake_urlopen)
    rows = mig.fetch_token_catalog()

    assert [row["id"] for row in rows] == [2, 9, 3, 5, 10]
    assert len(calls) == 2


def _page_items(page, *, total):
    """第 ``page`` 页的满页（100 条）令牌载荷。"""
    start = (page - 1) * 100
    items = [{"id": start + offset + 1, "status": 1, "expired_time": -1}
             for offset in range(100)]
    return {"data": {"items": items, "total": total}}


def test_fetch_token_catalog_raises_past_page_limit(monkeypatch):
    """目录超过翻页上限：必须显式失败，不能返回截断目录。

    截断会让子 KEY 的 parent 不在目录里，``_root_of`` 静默把子 KEY 当成 root。
    """
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-secret")
    monkeypatch.delenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", raising=False)
    calls = []

    def fake_urlopen(request, timeout=0):
        calls.append(request)
        page = int(request.full_url.split("p=")[1].split("&")[0])
        return _FakeResponse(_page_items(page, total=2100))   # 21 页

    monkeypatch.setattr(mig.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(mig.MigrationError, match="token factory pagination limit"):
        mig.fetch_token_catalog()
    assert len(calls) == mig.MAX_CATALOG_PAGES == 20


def test_fetch_token_catalog_accepts_full_last_page_without_remainder(monkeypatch):
    """恰好 20 页且 total=2000：目录已取完，不能误报分页上限。"""
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-secret")
    monkeypatch.delenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", raising=False)
    calls = []

    def fake_urlopen(request, timeout=0):
        calls.append(request)
        page = int(request.full_url.split("p=")[1].split("&")[0])
        return _FakeResponse(_page_items(page, total=2000))

    monkeypatch.setattr(mig.urllib.request, "urlopen", fake_urlopen)
    rows = mig.fetch_token_catalog()
    assert len(rows) == 2000
    assert len(calls) == mig.MAX_CATALOG_PAGES


def test_fetch_root_models_keeps_the_plaintext_key_local(monkeypatch):
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-secret")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", "18")
    calls = []

    def fake_urlopen(request, timeout=0):
        calls.append(request)
        if request.full_url.endswith("/token/2/key"):
            return _FakeResponse({"data": {"key": "plain-key"}})
        assert request.full_url.endswith("/v1/models")
        return _FakeResponse({"data": [
            {"id": "auto"},
            {"id": "qwen3.8-27b", "supported_endpoint_types": ["openai"]},
            {"id": "claude", "supported_endpoint_types": ["anthropic"]},
            {"id": "txt"},
            {"id": 123},
        ]})

    monkeypatch.setattr(mig.urllib.request, "urlopen", fake_urlopen)
    assert mig.fetch_root_models(2) == (["qwen3.8-27b", "txt"], True)

    key_request, models_request = calls
    assert key_request.get_method() == "POST"
    assert key_request.get_header("Authorization") == "Bearer admin-secret"
    assert key_request.get_header("New-api-user") == "18"
    assert models_request.get_header("Authorization") == "Bearer plain-key"
    assert models_request.get_header("New-api-user") is None
    assert "plain-key" not in json.dumps(mig.fetch_root_models.__doc__)
