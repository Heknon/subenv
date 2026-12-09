"""In-process tier: a flat tree holding only the realm's private distributions."""

from __future__ import annotations

import shutil
from pathlib import PurePosixPath

from . import register_tier
from ..errors import SubenvError
from ..layout import link_or_copy


class InProcessTier:
    name = "in-process"
    cost = 10

    def install(self, ctx) -> dict:
        plan, layout = ctx.plan, ctx.layout
        site = layout.site(plan.spec.key)
        if site.exists():
            shutil.rmtree(site)
        site.mkdir(parents=True)
        for name in plan.private:
            dist = plan.staged[name]
            src_site = dist.dist_info.parent
            for rel in dist.files:
                parts = PurePosixPath(rel).parts
                if not parts or parts[0] == ".." or "__pycache__" in parts:
                    continue  # scripts and headers outside the site dir stay with the staging venv
                src = src_site.joinpath(*parts)
                if src.is_file():
                    link_or_copy(src, site.joinpath(*parts))
            info = site / dist.dist_info.name
            if not info.exists():
                raise SubenvError(f"{name} has no RECORD entry for its metadata; reinstall with 'subenv sync'")
        return {
            "name": plan.spec.name,
            "key": plan.spec.key,
            "tier": self.name,
            "site": layout.relative(site),
            "plain": sorted(plan.plain_prefixes),
            "qualified": sorted(plan.qualified_prefixes),
            "plain_dists": plan.plain,
            "qualified_dists": sorted(plan.qualified),
        }


register_tier(InProcessTier())
