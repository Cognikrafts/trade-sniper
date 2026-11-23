from .base import READ_METHODS, BrokerBase, BrokerError, PlaceResult, ReadOnlyBroker

__all__ = ["READ_METHODS", "BrokerBase", "BrokerError", "PlaceResult", "ReadOnlyBroker", "make_broker"]


def make_broker(settings):
    if settings.broker == "sim":
        from .sim import SimBroker
        return SimBroker()
    from .openalgo import OpenAlgoBroker
    return OpenAlgoBroker(settings.openalgo_url, settings.openalgo_api_key)
