#!/usr/bin/env python3
"""Build the Stash plugin source published on GitHub Pages.

Every plugins/<dir>/<plugin_id>.yml becomes one package. Output:

    <out>/index.yml          the source index Stash reads
    <out>/<plugin_id>.zip    one package per plugin
    <out>/index.html         a landing page listing the plugins

Add the published index.yml URL in Stash under Settings -> Plugins ->
Available Plugins -> Add Source. The index format matches what Stash's
package manager reads (pkg/pkg in stashapp/stash) and what
stashapp/CommunityScripts' build_site.sh produces.

Manifest conventions (same as CommunityScripts):
  - a line starting with '#pkgignore' leaves the plugin out of the index
  - '# requires: other_id, another_id' declares package dependencies

Usage: python3 scripts/build_index.py [out_dir] [--site-url URL]   (default: _site)
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import List, NamedTuple, Optional

ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "plugins"
# Development-only paths kept out of the packages Stash installs.
EXCLUDED_PARTS = {"tests", "__pycache__", ".mypy_cache", ".pytest_cache"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo"}
EXCLUDED_NAMES = {".gitignore", ".DS_Store"}
# Fixed timestamp so the same sources always produce a byte-identical zip.
ZIP_DATE = (1980, 1, 1, 0, 0, 0)


class Package(NamedTuple):
    id: str
    name: str
    description: str
    version: str
    date: str
    path: str
    sha256: str
    requires: List[str]
    files: List[str]


def git(*args: str) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "TZ": "UTC0"},
    )
    return out.stdout.strip()


def manifest_field(text: str, key: str, source: Path, default: Optional[str] = None) -> str:
    """Read a top-level scalar from a plugin manifest without a YAML library."""
    m = re.search(rf"^{key}:[ \t]*(.+?)[ \t]*$", text, re.MULTILINE)
    if not m:
        if default is not None:
            return default
        raise SystemExit(f"{source.relative_to(ROOT)}: missing top-level '{key}:'")
    value = m.group(1)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


def package_files(plugin_dir: Path) -> List[Path]:
    """Files tracked by git in the plugin dir, minus development-only paths."""
    tracked = git("ls-files", "-z", "--", str(plugin_dir.relative_to(ROOT))).split("\0")
    files = []
    for rel in tracked:
        if not rel:
            continue
        p = ROOT / rel
        parts = set(p.relative_to(plugin_dir).parts)
        if parts & EXCLUDED_PARTS or p.suffix in EXCLUDED_SUFFIXES or p.name in EXCLUDED_NAMES:
            continue
        files.append(p)
    return sorted(files)


def build_zip(dest: Path, plugin_dir: Path, files: List[Path]) -> None:
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            info = zipfile.ZipInfo(f.relative_to(plugin_dir).as_posix(), date_time=ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if os.access(f, os.X_OK) else 0o644) << 16
            zf.writestr(info, f.read_bytes())


def build_package(manifest: Path, out: Path) -> Optional[Package]:
    text = manifest.read_text(encoding="utf-8")
    if re.search(r"^#pkgignore", text, re.MULTILINE):
        return None
    plugin_dir = manifest.parent
    plugin_id = manifest.stem  # Stash uses the manifest file name as the plugin ID
    rel_dir = str(plugin_dir.relative_to(ROOT))
    commit = git("log", "-1", "--format=%h", "--", rel_dir)
    date = git("log", "-1", "--date=format-local:%Y-%m-%d %H:%M:%S", "--format=%ad", "--", rel_dir)
    if not commit or not date:
        raise SystemExit(f"{rel_dir}: no git history; commit it first (CI needs fetch-depth: 0)")

    files = package_files(plugin_dir)
    if manifest not in files:
        raise SystemExit(f"{manifest.relative_to(ROOT)} is not tracked by git")
    zip_path = out / f"{plugin_id}.zip"
    build_zip(zip_path, plugin_dir, files)

    req = re.search(r"^#[ \t]*requires:[ \t]*(.+)$", text, re.MULTILINE)
    return Package(
        id=plugin_id,
        name=manifest_field(text, "name", manifest),
        description=manifest_field(text, "description", manifest, default=""),
        version=f"{manifest_field(text, 'version', manifest, default='0')}-{commit}",
        date=date,
        path=zip_path.name,
        sha256=hashlib.sha256(zip_path.read_bytes()).hexdigest(),
        requires=[r.strip() for r in req.group(1).split(",") if r.strip()] if req else [],
        files=[f.relative_to(plugin_dir).as_posix() for f in files],
    )


def yaml_str(s: str) -> str:
    # A JSON string is a valid YAML double-quoted scalar.
    return json.dumps(s, ensure_ascii=False)


def render_index_yml(packages: List[Package]) -> str:
    out = []
    for p in packages:
        out.append(
            f"- id: {yaml_str(p.id)}\n"
            f"  name: {yaml_str(p.name)}\n"
            f"  metadata:\n"
            f"    description: {yaml_str(p.description)}\n"
            f"  version: {yaml_str(p.version)}\n"
            f"  date: {yaml_str(p.date)}\n"
            f"  path: {yaml_str(p.path)}\n"
            f"  sha256: {yaml_str(p.sha256)}\n"
        )
        if p.requires:
            out.append("  requires:\n" + "".join(f"    - {yaml_str(r)}\n" for r in p.requires))
    return "".join(out) if out else "[]\n"


def render_index_html(packages: List[Package], site_url: Optional[str]) -> str:
    source = f"{site_url.rstrip('/')}/index.yml" if site_url else "index.yml"
    rows = "\n".join(
        f"""      <li>
        <h2>{html.escape(p.name)} <span class="ver">{html.escape(p.version)}</span></h2>
        <p>{html.escape(p.description)}</p>
        <p class="meta">ID <code>{html.escape(p.id)}</code> · updated {html.escape(p.date)} UTC ·
          <a href="{html.escape(p.path)}">download zip</a></p>
      </li>"""
        for p in packages
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stash plugins</title>
<style>
  :root {{ --bg: #fff; --fg: #1f2328; --muted: #59636e; --line: #d1d9e0; --code: #f6f8fa; --accent: #0969da; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg: #0d1117; --fg: #e6edf3; --muted: #9198a1; --line: #3d444d; --code: #151b23; --accent: #4493f8; }}
  }}
  body {{ margin: 0; background: var(--bg); color: var(--fg); font: 16px/1.5 system-ui, sans-serif; }}
  main {{ max-width: 46rem; margin: 0 auto; padding: 2rem 1rem; }}
  h1 {{ margin: 0 0 .25rem; }}
  .lead, .meta, .ver {{ color: var(--muted); }}
  .ver {{ font-size: .8em; font-weight: normal; }}
  .source {{ display: flex; gap: .5rem; margin: 1rem 0 2rem; }}
  .source code {{ flex: 1; overflow-x: auto; white-space: nowrap; padding: .5rem .75rem;
    background: var(--code); border: 1px solid var(--line); border-radius: 6px; }}
  button {{ font: inherit; padding: .5rem .9rem; border: 1px solid var(--line); border-radius: 6px;
    background: var(--code); color: var(--fg); cursor: pointer; }}
  ul {{ list-style: none; padding: 0; margin: 0; }}
  li {{ border-top: 1px solid var(--line); padding: 1rem 0; }}
  li h2 {{ font-size: 1.15rem; margin: 0; }}
  li p {{ margin: .25rem 0; }}
  a {{ color: var(--accent); }}
</style>
</head>
<body>
<main>
  <h1>Stash plugins</h1>
  <p class="lead">To install, open Stash and go to <b>Settings → Plugins → Available Plugins → Add Source</b>,
    then paste this URL:</p>
  <div class="source"><code id="src">{html.escape(source)}</code><button id="copy" type="button">Copy</button></div>
  <ul>
{rows}
  </ul>
</main>
<script>
  const src = document.getElementById("src");
  if (!/^https?:/.test(src.textContent)) src.textContent = new URL("index.yml", location.href).href;
  document.getElementById("copy").addEventListener("click", async (e) => {{
    try {{ await navigator.clipboard.writeText(src.textContent); e.target.textContent = "Copied"; }}
    catch {{ e.target.textContent = "Copy failed"; }}
  }});
</script>
</body>
</html>
"""


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out_dir", nargs="?", default="_site")
    ap.add_argument("--site-url", help="public base URL, shown on the landing page")
    args = ap.parse_args(argv)

    out = Path(args.out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    manifests = sorted(PLUGINS_DIR.glob("*/*.yml"))
    ids = [m.stem for m in manifests]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise SystemExit(f"duplicate plugin IDs: {', '.join(dupes)}")

    packages = [p for p in (build_package(m, out) for m in manifests) if p is not None]
    known = {p.id for p in packages}
    for p in packages:
        missing = [r for r in p.requires if r not in known]
        if missing:
            print(f"warning: {p.id} requires {missing}, which are not in this source", file=sys.stderr)

    (out / "index.yml").write_text(render_index_yml(packages), encoding="utf-8")
    (out / "index.html").write_text(render_index_html(packages, args.site_url), encoding="utf-8")
    for p in packages:
        print(f"{p.id} {p.version} ({p.date} UTC): {', '.join(p.files)}")
    print(f"{len(packages)} plugin(s) -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
