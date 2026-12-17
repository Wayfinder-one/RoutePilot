import pytest

from router.routing.route_set import RouteSetInvariantError, route_set_indices
from router.routing.tree import tree_from_dict
from tests.routing_fixtures import tree_dict


def enabled(tree_id, *, default=False, root_token_id=0):
    return tree_from_dict(tree_dict(
        tree_id, enabled=True, default=default, root_token_id=root_token_id))


def test_enabled_graph_requires_root_token():
    trees = [tree_from_dict(tree_dict("main", enabled=True, default=True)),
             tree_from_dict(tree_dict("side", enabled=True, root_token_id=3))]
    with pytest.raises(RouteSetInvariantError) as exc:
        route_set_indices(trees)
    assert exc.value.code == "root_token_id_required"
    assert exc.value.tree_ids == ("main",)


def test_default_graph_without_root_token_is_rejected():
    with pytest.raises(RouteSetInvariantError) as exc:
        route_set_indices([enabled("main", default=True, root_token_id=0)])
    assert exc.value.code == "root_token_id_required"
    assert exc.value.tree_ids == ("main",)


def test_root_conflict_across_enabled_graphs():
    trees = [tree_from_dict(tree_dict("main", enabled=True, default=True,
                                      root_token_id=2)),
             tree_from_dict(tree_dict("side", enabled=True, root_token_id=2))]
    with pytest.raises(RouteSetInvariantError) as exc:
        route_set_indices(trees)
    assert exc.value.code == "root_token_conflict"
    assert exc.value.root_token_id == 2
    assert exc.value.tree_ids == ("main", "side")


def test_default_graph_root_hits_default_and_others_fall_back():
    trees = [tree_from_dict(tree_dict("main", enabled=True, default=True,
                                      root_token_id=5)),
             tree_from_dict(tree_dict("grid", enabled=True, root_token_id=2))]
    default, mapping = route_set_indices(trees)
    assert default == "main"
    assert mapping == {2: "grid", 5: "main"}


def test_route_set_rejects_missing_default():
    with pytest.raises(RouteSetInvariantError) as exc:
        route_set_indices([enabled("main", root_token_id=2)])
    assert exc.value.code == "no_default_tree"
    assert exc.value.tree_ids == ()


def test_route_set_rejects_multiple_defaults():
    with pytest.raises(RouteSetInvariantError) as exc:
        route_set_indices([
            enabled("main", default=True, root_token_id=2),
            enabled("other", default=True, root_token_id=3),
        ])
    assert exc.value.code == "no_default_tree"
    assert exc.value.tree_ids == ("main", "other")


def test_route_set_zero_enabled_is_legal():
    default, mapping = route_set_indices([])
    assert default is None and mapping == {}
