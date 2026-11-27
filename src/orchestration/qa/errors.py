from src.services.provider_runtime import QAProviderNotConfiguredError


class QAProviderInvokeError(RuntimeError):
    pass


__all__ = ["QAProviderInvokeError", "QAProviderNotConfiguredError"]
