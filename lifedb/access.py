"""Expose exactly the same readers to discovery, scripts and saved queries."""


def discover(query, catalog, *, sources, unavailable, usage, summaries=None, aliases=None):
    """Search only descriptions of capabilities explicitly exposed by the current host."""
    if not isinstance(query, str) or len(query) > 100:
        raise ValueError("Expected a short topic or function name")
    q = query.strip().casefold()
    if q in {"sources", "来源"}:
        return {"sources": sources}
    names = (
        summaries if summaries is not None else {name: info["description"] for name, info in catalog.items()}
    )
    answer = {"unavailable": list(unavailable)} if unavailable else {}
    if not q:
        return {**answer, "functions": names, "usage": usage}
    aliases = aliases or {}
    matched = (
        [q]
        if q in catalog
        else [
            name
            for name, info in catalog.items()
            if q in " ".join((name, aliases.get(name, ""), names[name], info["description"])).casefold()
        ]
    )
    if not matched:
        return {
            **answer,
            "functions": names,
            "hint": "No available match. Check discover(query='sources').",
        }
    answer["details"] = {name: catalog[name] for name in matched[:3]}
    if len(matched) > 3:
        answer["also_matched"] = matched[3:]
    return answer


def reader_scope(registry, readers, known):
    """A field-only catalog never implicitly grants access to neighboring databases."""
    if readers is None:
        return None if registry is None else frozenset()
    if isinstance(readers, str):
        readers = [s.strip() for s in readers.split(",")]
    scope = frozenset(readers)
    if not scope <= set(known):
        raise ValueError("Unknown built-in source. Check the host's source catalog.")
    return scope


def _scoped(names, readers):
    if readers is None:
        return set(names)
    allowed = set(readers) | {"around"}
    if "messages" in readers:
        allowed.add("contexts")
    if readers:
        allowed.add("timeline")
    return set(names) & allowed


def _page_function(name):
    return name not in {"around", "contexts", "status"}


def _project(call):
    """Filter only fields already returned by a trusted reader. Never infer SQL from a display field."""

    def read(*args, **kwargs):
        fields = kwargs.pop("fields", None)
        compact = kwargs.pop("compact", False)
        if fields is None and compact is False:
            return call(*args, **kwargs)
        if type(compact) is not bool:
            raise ValueError("compact must be boolean")
        if fields is not None and (
            not isinstance(fields, list)
            or not 1 <= len(fields) <= 64
            or not all(isinstance(f, str) and 0 < len(f) <= 128 for f in fields)
            or len(fields) != len(set(fields))
        ):
            raise ValueError("fields must name 1..64 different row fields")
        page = call(*args, **kwargs)
        rows = page.get("items") if isinstance(page, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("This view does not return rows")
        if fields is None:
            fields = list(dict.fromkeys(k for row in rows for k in row))
        meta = {k: v for k, v in page.items() if k != "items"}
        if compact:
            return {**meta, "columns": fields, "rows": [[r.get(k) for k in fields] for r in rows]}
        return {**meta, "items": [{k: r[k] for k in fields if k in r} for r in rows]}

    return read


def _limit_timeline(call, allowed):
    def timeline(date=None, sources=None, **kwargs):
        if sources is None:
            sources = sorted(allowed)
        if (
            not isinstance(sources, list)
            or not sources
            or any(not isinstance(k, str) or k not in allowed for k in sources)
        ):
            raise ValueError("Choose timeline sources from this query's permitted readers")
        return call(date=date, sources=sources, **kwargs)

    return timeline


class Access:
    """One capability set for discovery, ad hoc execution and stored calls in this request."""

    def __init__(self, registry=None, readers=None, hourly=()):
        self.snapshot = registry.snapshot() if registry is not None else None
        self.readers = readers
        self.hourly = frozenset(hourly)

    def names(self, names, readers):
        allowed = _scoped(names, readers)
        if readers is not None and not self.hourly.intersection(readers):
            allowed.discard("timeline")
        return allowed

    def discover(self, query, catalog, *, sources, unavailable, usage, summaries=None, aliases=None):
        names = self.names(catalog, self.readers)
        details = {}
        for name, spec in catalog.items():
            if name not in names:
                continue
            params = dict(spec["parameters"])
            if name == "timeline" and self.readers is not None:
                params["sources"] = sorted(self.hourly.intersection(self.readers))
            if _page_function(name):
                params.update(
                    fields="optional list of output fields per item",
                    compact="true for columns and rows instead of items",
                )
            details[name] = {**spec, "parameters": params}
            if name == "timeline" and self.readers is not None:
                details[name]["example"] = "timeline(date=yesterday)"
        if self.readers is not None:
            sources = {k: v for k, v in sources.items() if k in self.readers}
            unavailable = [k for k in unavailable if k in self.readers]
        if self.snapshot is not None:
            if isinstance(query, str) and query.strip().casefold() in ("tables", "表", "sources", "来源"):
                tables = self.snapshot.describe()
                if query.strip().casefold() in ("tables", "表"):
                    return {"tables": tables}
                sources = dict(sources)
                for name, info in tables.items():
                    if name in sources:
                        sources[name] = {**sources[name], "table": info}
                    else:
                        sources[name] = {**info, "via": "select"}
            extra = self.snapshot.functions(self.readers)
            if (set(extra) & set(details)) - {"around"}:
                raise ValueError("Conflicting query names")
            details = {**extra, **details}
            usage = (
                "Use discover('tables') for select columns and availability. Check page.has_more. "
                "Filters on mounted tables go to their hosts. 16 reads, 24 KiB result. "
                "today/yesterday use UTC+8. Check each table's clock."
            )
        labels = {k: (summaries or {}).get(k, v["description"]) for k, v in details.items()}
        return discover(
            query,
            details,
            sources=sources,
            unavailable=unavailable,
            usage=usage,
            summaries=labels,
            aliases=aliases,
        )

    def native(self, run, readers):
        exports = run.exports()
        names = self.names(exports, readers)
        allowed = {}
        for name, call in exports.items():
            if name not in names:
                continue
            if name == "timeline" and readers is not None:
                call = _limit_timeline(call, self.hourly.intersection(readers))
            allowed[name] = _project(call) if _page_function(name) else call
        return allowed

    def bindings(self, run):
        allowed = self.native(run, self.readers)
        if self.snapshot is not None:
            extra = self.snapshot.bindings(run, self.readers)
            if set(extra) & set(allowed):
                raise ValueError("Conflicting query names")
            allowed.update(extra)
        return allowed
