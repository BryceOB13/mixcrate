"""Errors carry a hint that tells the user what to do next."""


class MixCrateError(Exception):
    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.message, self.hint = message, hint

    def __str__(self) -> str:
        return f"{self.message}\n  -> {self.hint}" if self.hint else self.message


class ConfigError(MixCrateError):
    pass


class MissingDependency(MixCrateError):
    pass


class UnsupportedURL(MixCrateError):
    pass


class ProviderError(MixCrateError):
    pass


class AcquisitionUnavailable(ProviderError):
    """The source has no file for this track."""


class AnalysisError(MixCrateError):
    pass
