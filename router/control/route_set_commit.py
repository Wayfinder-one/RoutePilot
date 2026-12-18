"""启用集合写入的机械提交协议（图与 JEV 目录共用）。

两个写用例各自完成自己的领域工作后，剩下的事务步骤完全相同：把已暂存的
:class:`~router.store.file_batch.FileBatch` 提交、读取启用集合、计算并复核
组合发布指纹、装配候选快照、发布。本模块只承载这段协议——它不含任何领域
校验，也不判断「这个异常是否可保留」：拒绝谓词由调用方注入。

``GraphService`` 的启停/默认图/启用图保存与 ``JevCatalogService`` 的目录 CRUD
都把已暂存的批次交给 :meth:`RouteSetCommitter.commit`，因此两个服务不再各自
实现一份 rollback/discard 顺序。

**发布失败一律回滚，除非调用方显式注入拒绝谓词**（``keep_rejection``）：

* 未注入（默认，即 ``None``）：提交成功后的任何发布失败都回滚批次（恢复旧
  字节）、丢弃暂存文件并抛出原异常。Graph 的全部启用集合写入与 JEV 会改写引用
  图字节的修改都走这条路径——半份路由集绝不允许落盘。
* 注入了谓词且谓词对异常返回 ``True``：保留已提交字节，把异常记进发布器
  （``publisher.record_error``）并返回 :class:`PublishRejection`（原异常 +
  ``publisher.status()``），由调用方构造响应里的 ``publish_error``。只有 JEV
  的 ``strict_publish=False`` 写入会注入谓词，且该谓词只放行 4xx 类拒绝
  （``JevCatalogError``、``ValidationFailed``、``JevCredentialError(<500)``）；
  token-factory 5xx、其它内部异常、I/O 与发布指纹漂移一律回滚。

本模块不 import 任何 JEV 异常或 JEV 服务：异常分类只留在
``router.control.jev_services``。

**阶段边界（安全边界，与谓词无关）**：

* **提交阶段**——``batch.commit()`` 本身抛出的任何异常：一律回滚到旧字节、丢弃
  暂存文件并抛出原异常，谓词不参与。提交可能已经替换了批次里的部分文件，把这种
  失败交给「保留」会留下部分替换的字节。
* **提交后阶段**——组合指纹计算/复核、``prepare()``、``publish()`` 的失败：才由
  ``keep_rejection`` 裁决；不放行时回滚把文件恢复到旧字节，再抛出原异常。

另一条安全边界：只有 ``Exception`` 才可能被谓词放行；``KeyboardInterrupt``/
``SystemExit`` 等进程级异常仍按回滚并抛出处理，绝不转成响应。

JEV 特有的恢复策略（回滚后用 ``publisher.refresh()`` 重建旧快照）不在这里：它由
``JevCatalogService`` 在捕获 ``commit()`` 抛出的异常后执行，Graph 回滚后直接
抛出（后台重载会跟上）。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from router.control.publishing import PreparedRouteSet, SnapshotPublisher
from router.store.file_batch import FileBatch
from router.store.routing_trees import GraphChangedDuringLoad, GraphStorageError

logger = logging.getLogger(__name__)

#: 提交成功后发布失败的拒绝谓词：返回 ``True`` 表示保留已提交字节并报告。
#: 只由调用方注入（JEV 非严格写入），本模块不认识任何具体异常类别。
PublishRejectionCheck = Callable[[Exception], bool]


@dataclass(frozen=True)
class PublishRejection:
    """被谓词放行的发布失败结果：原异常 + 失败时的发布器状态。"""

    error: Exception
    status: dict


class RouteSetCommitter:
    """已暂存批次的唯一提交点：提交 → 装配 → 复核指纹 → 发布。"""

    def __init__(self, publisher: SnapshotPublisher):
        self.publisher = publisher

    def commit(
        self,
        batch: FileBatch,
        *,
        keep_rejection: PublishRejectionCheck | None = None,
    ) -> PreparedRouteSet | PublishRejection:
        """提交批次并发布完整路由集；发布失败默认回滚，谓词放行时保留并报告。

        调用方必须在自己的写者锁内、并且已经暂存完 ``batch``（图文档 + 可选的
        JEV 目录）。成功时返回已发布的路由集。

        * ``batch.commit()`` 失败 → 一律回滚 + 丢弃暂存文件 + 抛原异常，谓词不参与；
        * 提交成功后的失败（指纹计算/复核、``prepare()``、``publish()``）→
          ``keep_rejection`` 为 ``None`` 时回滚 + 抛原异常；注入的谓词对
          ``Exception`` 返回 ``True`` 时保留已提交字节、记录错误并返回
          :class:`PublishRejection`。

        进程级异常（``KeyboardInterrupt``/``SystemExit``）永不转成结果，始终回滚
        并抛出。

        ``keep_rejection`` 必须是**无副作用的纯判定**：它只回答「这次异常能否
        保留」，不得读写文件、发布器或批次。谓词自身抛出的异常不会被捕获——它会
        顶替原异常冒出，并且**跳过回滚**（批次停在已提交状态），调用方必须自己
        承担这种后果。
        """
        # 阶段 1：机械提交。失败可能留下部分已替换的字节，必须回滚后抛出；
        # 这里绝不允许「保留」介入。
        try:
            batch.commit()
        except BaseException:
            self._rollback(batch)
            raise
        # 阶段 2：提交成功之后的装配/复核/发布。只有这一阶段的失败按谓词裁决。
        try:
            # 组合指纹（图路由集 + JEV 目录）：目录 revision 变化也必须让候选
            # 快照与发布判定失效，否则 Key-only 更新会漏发布。
            fingerprint = self.publisher.route_fingerprint()
            prepared = self.publisher.prepare(
                self.publisher.trees.enabled(), fingerprint)
            if self.publisher.route_fingerprint() != fingerprint:
                raise GraphChangedDuringLoad(
                    "catalog or route set changed during publish")
            self.publisher.publish(prepared)
        except BaseException as exc:
            if isinstance(exc, Exception) and keep_rejection is not None \
                    and keep_rejection(exc):
                batch.discard()
                self.publisher.record_error(exc)
                return PublishRejection(exc, self.publisher.status())
            self._rollback(batch)
            raise
        batch.discard()
        return prepared

    def _rollback(self, batch: FileBatch) -> None:
        """恢复旧字节；回滚失败标记 stale 后抛出（依赖方必须重新加载）。"""
        try:
            batch.rollback()
        except GraphStorageError as exc:
            logger.exception("route set batch rollback failed")
            self.publisher.record_error(exc)
            raise
        finally:
            # ``rollback()`` 自己会 discard；这里兜底异常类型不在其捕获范围内时
            # 也不留下暂存文件（``discard()`` 是幂等的）。
            batch.discard()
