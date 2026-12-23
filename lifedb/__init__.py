"""LifeDB: composable local queries."""


# Hosts that only embed the runtime need no SQLite readers or application catalog.
def __getattr__(name):
    if name == "CodeMode":
        from .code import CodeMode

        return CodeMode
    raise AttributeError(name)
