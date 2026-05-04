"""Post-process the omnigtm.ai mirror.

Downloads any missing assets and rewrites external https:// URLs in HTML and
JavaScript modules to local vendor paths so the mirror can be served offline.

Idempotent, re-running is safe.

Usage:
    python3 tools/finalize_mirror.py
"""
from __future__ import annotations

import hashlib
import pathlib
import posixpath
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from html import unescape
from typing import Optional, Set


URL_RE = re.compile(r'https://[^\s"\'`<>()]+')

INTERNAL_HOSTS = frozenset({'omnigtm.ai', 'www.omnigtm.ai'})

# Hosts whose URLs should be fetched and rewritten to local vendor paths.
MIRRORABLE_HOSTS = frozenset({
    'framerusercontent.com',
    'fonts.gstatic.com',
    'events.framer.com',
})

# Hosts where URLs stay external. Social media, third-party services, Framer's
# own runtime endpoints (form submission, editor, icon fetches), and developer
# references that can't or shouldn't be vendored.
EXTERNAL_LEAVE = frozenset({
    'www.facebook.com', 'www.instagram.com', 'www.youtube.com',
    'www.x.com', 'twitter.com', 'www.twitter.com',
    'sergeyski.com', 'www.googletagmanager.com',
    'framer.com', 'www.framer.com',
    'frameruni.link', 'phosphoricons.com',
    'screenshot.framer.invalid', 'api.framer.com', 'reactjs.org',
})

USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/124.0 Safari/537.36'
)


def _trim(u: str) -> str:
    return u.rstrip(',.;:')


class Mirror:
    """Post-processor for a Framer-style static mirror at `root`."""

    def __init__(self, root: pathlib.Path, source_origin: str = 'https://omnigtm.ai'):
        self.root = root.resolve()
        self.vendor = self.root / 'vendor'
        self.source_origin = source_origin.rstrip('/')
        self._fetched: Set[str] = set()
        self._failed: Set[str] = set()
        self._html_stems = {p.stem for p in self.root.glob('*.html')}

    # ------------------------------------------------------------------ I/O

    def fetch(self, url: str, dest: pathlib.Path) -> bool:
        """Download `url` to `dest` if not already present. Return True on a
        fresh download, False if cached or failed."""
        if dest.exists() and dest.is_file() and dest.stat().st_size > 0:
            return False
        if url in self._failed:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            dest.write_bytes(data)
            self._fetched.add(url)
            return True
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
            self._failed.add(url)
            print(f"  FAIL {url[:90]}: {e}", file=sys.stderr)
            return False

    # --------------------------------------------------------- URL mapping

    @staticmethod
    def _host_dir(host: str) -> str:
        return host.replace('.', '_')

    def vendor_path(self, url: str) -> pathlib.Path:
        """Local on-disk path for a URL (query string ignored)."""
        p = urllib.parse.urlparse(url)
        return self.vendor / self._host_dir(p.netloc) / p.path.lstrip('/')

    def map_url(self, decoded: str) -> Optional[str]:
        """Return a mirror-root-relative path that should replace this URL,
        or None to leave it as-is."""
        p = urllib.parse.urlparse(decoded)
        host = p.netloc

        if host in EXTERNAL_LEAVE:
            return None

        if host in INTERNAL_HOSTS:
            slug = p.path.strip('/').split('/')[-1] if p.path.strip('/') else ''
            if not slug:
                return 'index.html'
            if slug in self._html_stems:
                return f'{slug}.html'
            return None

        # Bare-host preconnect / dns-prefetch hints. Rewriting them substitutes
        # a short prefix that corrupts longer URLs sharing the same host.
        if (not p.path or p.path == '/') and not p.query:
            return None

        if host in MIRRORABLE_HOSTS:
            local = self.vendor_path(decoded)
            if not local.exists():
                # Framer's CDN serves the original (highest-res) image when
                # called with no query string, so prefer the bare URL.
                if host == 'framerusercontent.com' and p.query:
                    self.fetch(f'https://{host}{p.path}', local)
                else:
                    self.fetch(decoded, local)
            if not local.exists():
                return None
            return local.relative_to(self.root).as_posix()

        if host == 'fonts.googleapis.com':
            q_hash = hashlib.md5(p.query.encode()).hexdigest()[:10]
            local = self.vendor / 'fonts_googleapis_com' / 'css2' / f'{q_hash}.css'
            if not local.exists():
                if not self.fetch(decoded, local):
                    return None
                self._rewrite_css(local)
            return local.relative_to(self.root).as_posix()

        return None

    # -------------------------------------------------------------- Passes

    def fetch_extras(self) -> None:
        """robots.txt, sitemap.xml — small things the original mirror skipped."""
        for path in ('robots.txt', 'sitemap.xml'):
            dest = self.root / path
            if dest.exists():
                continue
            url = f'{self.source_origin}/{path}'
            if self.fetch(url, dest):
                print(f"  fetched {path}")

    def rewrite_html(self) -> None:
        for h in sorted(self.root.glob('*.html')):
            self._rewrite_text_file(h, what='HTML', html_aware=True)

    def rewrite_vendor_js(self) -> None:
        for js in sorted(self.vendor.rglob('*.mjs')):
            self._rewrite_text_file(js, what='JS', html_aware=False)

    def _rewrite_text_file(
        self, path: pathlib.Path, *, what: str, html_aware: bool
    ) -> None:
        text = path.read_text(encoding='utf-8', errors='replace')
        replacements: dict[str, str] = {}
        for raw in set(URL_RE.findall(text)):
            if raw.startswith('https://${'):
                continue  # JS template literal interpolation, not a URL
            cleaned = _trim(raw)
            decoded = unescape(cleaned) if html_aware else cleaned
            local = self.map_url(decoded)
            if not local:
                continue
            replacements[cleaned] = local
            if html_aware and cleaned != decoded:
                replacements[decoded] = local
        if not replacements:
            return
        new = text
        # Longest-first to prevent shorter URLs from corrupting longer ones.
        for src in sorted(replacements, key=len, reverse=True):
            new = new.replace(src, replacements[src])
        if new != text:
            path.write_text(new, encoding='utf-8')
        rel = path.relative_to(self.root)
        print(f"  {rel}: rewrote {len(replacements)} URL forms ({what})")

    def _rewrite_css(self, css_path: pathlib.Path) -> None:
        """Rewrite https URLs inside a downloaded CSS file (e.g. Google Fonts
        @font-face declarations) to local vendor paths relative to the CSS file."""
        text = css_path.read_text(encoding='utf-8', errors='replace')

        def repl(m: re.Match) -> str:
            url = _trim(m.group(0))
            p = urllib.parse.urlparse(url)
            if p.netloc not in {'fonts.gstatic.com', 'framerusercontent.com'}:
                return url
            local = self.vendor_path(url)
            if not local.exists():
                self.fetch(url, local)
            if not local.exists():
                return url
            return posixpath.relpath(str(local), str(css_path.parent))

        new = URL_RE.sub(repl, text)
        if new != text:
            css_path.write_text(new, encoding='utf-8')

    # ----------------------------------------------------------- Reporting

    def report(self) -> None:
        external_left: dict[str, int] = {}
        for h in self.root.glob('*.html'):
            for url in URL_RE.findall(h.read_text(encoding='utf-8', errors='replace')):
                host = urllib.parse.urlparse(_trim(url)).netloc
                external_left[host] = external_left.get(host, 0) + 1
        print("\nRemaining external hosts in HTML (per occurrence):")
        for host, n in sorted(external_left.items(), key=lambda kv: -kv[1]):
            tag = '(intentional)' if host in EXTERNAL_LEAVE or not host else ''
            print(f"  {n:4d}  {host}  {tag}")
        print(f"\nDownloaded this run: {len(self._fetched)}, failed: {len(self._failed)}")

    # ---------------------------------------------------------- Top-level

    def run(self) -> None:
        print("Pass: extras (robots, sitemap)")
        self.fetch_extras()
        print("Pass: HTML")
        self.rewrite_html()
        print("Pass: vendor JS modules")
        self.rewrite_vendor_js()
        self.report()


def main() -> None:
    root = pathlib.Path(__file__).resolve().parent.parent
    Mirror(root).run()


if __name__ == '__main__':
    main()
