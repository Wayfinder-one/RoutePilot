"""镜像构建契约：Dockerfile 本地源、standalone 部署入口与发布洁净检查。

`scripts/docker/{Dockerfile,.dockerignore,docker-build.sh,compose.yml}` 在开源版
不是"另一套部署方式"：两服务 standalone compose（Console/SQLite 卷 + Core 图/JEV
PVC + token-factory 环境 + 可选 VictoriaLogs）就是开源部署形态本身，镜像为它和
同构的 K8s 清单构建。因此几件事必须静态可证：

1. Dockerfile 里每个本地 ``COPY`` 源都真实存在（企业/163 部署脚本不在本树，
   也不能留下死引用或重新出现）；
2. 企业/163 私有脚本既不在镜像上下文，也不被重新包含；
3. standalone 部署入口保持激活，且不得回潮 ``ROUTER_JEV_API_KEY``——托管 JEV
   只经目录 ``token_id`` 向 token-factory 取 Key，``core.json`` 残留 ``jev``
   段会被 ``router.core_config`` 启动 fail-fast 拒绝；
4. 构建脚本在 rsync/SSH 之前拒绝脏工作区：tracked 修改或运行时源码未跟踪时，
   镜像 tag 里的 ``<short sha>`` 就不再等于镜像内容。

与企业版的唯一差异（有意）：企业版生产部署只有 sandlake-deploy 的 Helm chart，
把 compose 形态归档进 ``scripts/archive/``，对应断言是"历史入口已归档"；开源版
保留 compose 为部署形态，对应断言改为"入口保持激活且无 JEV 环境 Key 回潮"。
"""
from __future__ import annotations

import json
import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKER_DIR = ROOT / "scripts" / "docker"
DOCKERFILE = DOCKER_DIR / "Dockerfile"
DOCKERIGNORE = DOCKER_DIR / ".dockerignore"
BUILD_SCRIPT = DOCKER_DIR / "docker-build.sh"


def _copy_sources() -> list[str]:
    """Every local source path of a simple ``COPY`` line (no JSON form)."""
    sources: list[str] = []
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped.startswith("COPY "):
            continue
        parts = shlex.split(stripped)[1:-1]      # drop COPY and the destination
        sources.extend(parts)
    return sources


def test_every_local_docker_copy_source_exists():
    sources = _copy_sources()
    assert sources, "Dockerfile must copy the runtime sources"
    for source in sources:
        assert (ROOT / source).exists(), source


def test_archived_163_script_is_not_an_image_input():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    ignore = DOCKERIGNORE.read_text(encoding="utf-8")
    assert "configure_163_routepilot.py" not in dockerfile
    assert "configure_163_routepilot.py" not in ignore


#: 开源 standalone 部署入口：必须保持激活（企业版把它们归档进了
#: ``scripts/archive/``；开源版的部署形态就是这份 compose，不得归档或删除）。
STANDALONE_DEPLOYMENT_ENTRIES = (
    "scripts/docker/compose.yml",
    "scripts/docker/core-config.json",
    "scripts/docker/env.compose.example",
    "scripts/docker/docker-build.sh",
    "scripts/docker/.dockerignore",
)


def test_standalone_deployment_entries_stay_active_and_jev_free():
    for entry in STANDALONE_DEPLOYMENT_ENTRIES:
        path = ROOT / entry
        assert path.is_file(), f"{entry} is missing"
        # 托管 JEV 只经 token-factory token_id：JEV 环境 Key 不得回潮。
        assert "ROUTER_JEV_API_KEY" not in path.read_text(encoding="utf-8"), entry
    config = json.loads(
        (DOCKER_DIR / "core-config.json").read_text(encoding="utf-8"))
    # ``jev`` 段会让内核启动 fail-fast（router/core_config.REMOVED_SECTIONS）。
    assert "jev" not in config
    assert config["graphs"]["directory"] == "/data/graphs"
    compose_text = (DOCKER_DIR / "compose.yml").read_text(encoding="utf-8")
    # v7 边界：Core/Console 声明 token-factory 环境；图/JEV 目录挂独立 PVC。
    assert "ROUTER_TOKEN_FACTORY_BASE_URL" in compose_text
    assert "core-graphs:/data/graphs" in compose_text


def test_dockerfile_never_copies_archived_sources():
    for source in _copy_sources():
        assert not source.startswith("scripts/archive/"), source


def test_apply_default_routing_tree_describes_the_current_graph_version():
    source = (ROOT / "scripts" / "apply_default_routing_tree.py").read_text(
        encoding="utf-8")
    assert "v7" in source
    assert "v6" not in source


def test_release_build_requires_main_and_clean_runtime_sources():
    script = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert 'git -C "$SRC" branch --show-current' in script
    assert 'release images must be built from main' in script
    assert 'git -C "$SRC" diff --quiet' in script
    assert 'git -C "$SRC" diff --cached --quiet' in script
    assert "ls-files --others --exclude-standard" in script
    # 分支和洁净检查必须先于任何 rsync/SSH。
    branch_guard = script.index("release images must be built from main")
    guard = script.index("ls-files --others --exclude-standard")
    assert branch_guard < script.index("rsync -az")
    assert guard < script.index("rsync -az")
