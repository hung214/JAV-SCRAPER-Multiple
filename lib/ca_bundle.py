"""curl 於網路碟上無法讀取 CAfile（curl error 77）的本機副本機制。

打包版常被放在 NAS/映射盘（如 Z:\\）上运行，curl 无法从这类网络路径
读取 certifi 的 CAfile；启动时复制到本机用户目录后即可正常校验 TLS。
"""
import os

from curl_cffi import requests

import config


def prepare_local_ca_bundle() -> str:
    """把 certifi 的 CA 捆绑包复制到本机目录并返回其路径。

    复制失败时退回 certifi 原路径（本机运行场景不受影响）。
    """
    try:
        import certifi
        import shutil
        src = certifi.where()
        local_dir = config.DATA_DIR
        local_dir.mkdir(parents=True, exist_ok=True)
        dst = local_dir / "cacert.pem"
        if (not dst.exists()) or dst.stat().st_size != os.path.getsize(src):
            shutil.copyfile(src, dst)
        return str(dst)
    except Exception:
        try:
            import certifi
            return certifi.where()
        except Exception:
            return ""


class CALocalSession(requests.Session):
    """默认注入本机 CA 捆绑包的 curl_cffi Session。

    所有请求经 request() 统一走本地 CA 副本；显式传入 verify 的调用
    不受影响（setdefault 不覆盖已存在的键）。
    """

    def __init__(self, *args, ca_bundle: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self._ca_bundle = ca_bundle

    def request(self, *args, **kwargs):
        if self._ca_bundle:
            kwargs.setdefault("verify", self._ca_bundle)
        return super().request(*args, **kwargs)
