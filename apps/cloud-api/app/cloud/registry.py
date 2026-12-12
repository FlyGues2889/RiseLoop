import asyncio

from ..core.config import Settings
from .base import ServiceStatus
from .codearts import CodeArtsService
from .dcs import DcsService
from .kms import KmsService
from .maas import MaaSClient
from .modelarts import ModelArtsService
from .obs import ObsService
from .rds import RdsService


class CloudRegistry:
    # 这些组件探活只说明"适配层与配置项就绪"，主链路不依赖它们：
    # kms 不调用华为 KMS，obs 运行时无上传，codearts 只在研发期使用。
    ADVISORY_SERVICES = frozenset({"kms", "obs", "codearts"})

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.rds = RdsService(settings)
        self.redis = DcsService(settings)
        self.codearts = CodeArtsService(settings)
        self.maas = MaaSClient(settings)
        self.obs = ObsService(settings)
        self.kms = KmsService(settings)
        self.modelarts = ModelArtsService(settings)

    @property
    def services(self) -> tuple:
        return (
            self.rds,
            self.redis,
            self.codearts,
            self.maas,
            self.obs,
            self.kms,
            self.modelarts,
        )

    async def check_all(self) -> list[ServiceStatus]:
        # 串行会让 /health/deps 累加每组件的超时；并发探活把上限压到单个组件。
        return list(await asyncio.gather(*(service.check() for service in self.services)))

    async def close(self) -> None:
        for service in self.services:
            await service.close()


def build_registry(settings: Settings) -> CloudRegistry:
    return CloudRegistry(settings)