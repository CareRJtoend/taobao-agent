"""
取数层抽象：把「怎么拿到数据」和「多久拿一次」彻底解耦

面试题第 1 条要求"通过官方接口、授权数据源或其他符合平台规则的方式定时获取"。
本文件定义统一取数接口，调度层只依赖接口，不关心数据来自哪里。

    ManualFetcher  人工采集（当前默认）：运营截图/粘贴，Web 端入库
    MockFetcher    演练用：返回构造数据，验证调度链路但不产生外部请求
    HttpFetcher    授权数据源（预留）：接入服务商 API / 开放平台时实现 fetch()

为什么这样设计：
    淘宝商品页有 mtop 签名与设备指纹风控，爬虫方案存活周期极短且不合规。
    但"定时获取"的业务诉求真实存在——把取数做成可替换接口后，
    换成任何合规数据源时，调度层、存储层、分析层一行都不用改。

自检：python fetcher.py
"""
from abc import ABC, abstractmethod


class BaseFetcher(ABC):
    """取数接口：输入监控主键，返回快照字典；返回 None 表示本期无可采集数据"""

    name = "base"

    @abstractmethod
    def fetch(self, item_key):
        raise NotImplementedError


class ManualFetcher(BaseFetcher):
    """
    人工采集：数据由 Web 端提交入库，调度器不直接取数，
    只负责「提醒该采了」和「统计超时对象」——这本身就是合规取数的调度形态。
    """

    name = "manual"

    def fetch(self, item_key):
        return None


class MockFetcher(BaseFetcher):
    """演练用：验证调度链路能跑通，且不产生任何外部请求"""

    name = "mock"

    def __init__(self):
        self._round = 0

    def fetch(self, item_key):
        self._round += 1
        return {"title": item_key, "price": 100 + self._round, "sales": 10 * self._round}


class HttpFetcher(BaseFetcher):
    """
    授权数据源：接入服务商 API / 官方开放平台时实现这个方法。
    未实现时显式报错，避免"看起来支持、其实没实现"。
    """

    name = "http"

    def fetch(self, item_key):
        raise NotImplementedError("尚未接入授权数据源，请在 HttpFetcher.fetch 中实现请求与解析")


DEFAULT_FETCHER = ManualFetcher()


def get_fetcher(name=None):
    """按名字取实现；调度层只调用 get_fetcher().fetch(key)，不关心具体实现"""
    mapping = {"manual": ManualFetcher, "mock": MockFetcher, "http": HttpFetcher}
    return mapping.get(name or DEFAULT_FETCHER.name, ManualFetcher)()


if __name__ == "__main__":
    for fetcher_name in ("manual", "mock", "http"):
        fetcher = get_fetcher(fetcher_name)
        try:
            result = fetcher.fetch("演示型号@演示店")
            print(f"{fetcher_name:<7} → {result}")
        except NotImplementedError as err:
            print(f"{fetcher_name:<7} → 未实现：{err}")