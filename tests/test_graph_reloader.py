import asyncio
from types import SimpleNamespace

import pytest

from router.control.publishing import SnapshotPublisher
from router.control.reloader import GraphReloadWorker
from router.routing.tree import tree_from_dict
from router.store.routing_trees import GraphStorageError, RoutingTreeRepo
from tests.routing_fixtures import runtime_dict, tree_dict


def direct_graph(model):
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target", "type": "target", "priority": 1,
             "models": [{"model": model, "reasoning": None}]},
        ],
        "edges": [{
            "id": "e-start-target", "source": "start", "source_port": "out",
            "target": "target", "target_port": "in_1", "condition": None,
        }],
        "error_fallback": "target",
    }


def test_worker_background_loop_loads_changed_file(tmp_path):
    # 重载器只轮询图目录：不打开数据库。
    graph_dir = str(tmp_path / "routing-graph")
    repo = RoutingTreeRepo(graph_dir)
    repo.initialize()
    repo.create(tree_from_dict(tree_dict(
        root=direct_graph("fast"), enabled=True, default=True, root_token_id=5)))
    publisher = SnapshotPublisher(
        repo, jev_key_for=lambda service: "reload-secret")
    publisher.refresh()
    app = SimpleNamespace(state=SimpleNamespace(publisher=publisher))

    updated = tree_from_dict(tree_dict(
        root=direct_graph("fast"), sticky={"enabled": True, "ttl_seconds": 60},
        enabled=True, default=True, root_token_id=5,
    ))
    repo.update(updated, base_document_sha256=repo.get("main").document_sha256)

    async def scenario():
        worker = GraphReloadWorker(app.state.publisher, poll_seconds=0.01)
        await worker.start()
        try:
            for _ in range(100):
                if app.state.publisher.current.default_snapshot.tree.sticky.ttl_seconds == 60:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("background reload did not converge within one second")
        finally:
            await worker.close()

    asyncio.run(scenario())


def test_refresh_marks_stale_when_the_catalog_key_becomes_unavailable(tmp_path):
    """spec §5.3 重载路径：托管目录取不到 Key 时不得发布无凭据快照。

    启用校验 fail-closed：``refresh()`` 抛 ``GraphStorageError``（解析器的空 Key
    被转成 ``jev_key_unavailable``），发布器保留上一份可用路由集并把状态标成
    ``stale``，由 ``/readyz`` 暴露给编排层。
    """
    runtime = runtime_dict()
    runtime["jev"] = {**runtime["jev"], "id": "reload-jev"}
    repo = RoutingTreeRepo(str(tmp_path / "routing-graph"))
    repo.initialize()
    repo.create(tree_from_dict(tree_dict(
        root=direct_graph("fast"), enabled=True, default=True, root_token_id=5,
        runtime=runtime)))
    keys = {"value": "reload-secret"}
    app = SimpleNamespace(state=SimpleNamespace(publisher=SnapshotPublisher(
        repo, jev_key_for=lambda service: keys["value"])))

    app.state.publisher.refresh()
    assert app.state.publisher.status()["ready"] is True
    assert app.state.publisher.status()["stale"] is False

    keys["value"] = ""
    with pytest.raises(GraphStorageError, match="jev_key_unavailable"):
        app.state.publisher.refresh()

    status = app.state.publisher.status()
    assert status["ready"] is True  # 旧路由集保留，不回退成空快照
    assert status["stale"] is True
    assert "jev_key_unavailable" in status["last_load_error"]
