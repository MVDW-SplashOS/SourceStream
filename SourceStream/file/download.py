from .. import SourceStream

from ..vendor.SplashPyUtils import logger

import requests
import os


def _drain(fh):
    """Read the whole stream so truncated transfers raise here."""
    while fh.read(1 << 20):
        pass


def _verify_archive(content, filename, package_name, package_version):
    """Fully decompress the archive in memory so a truncated or corrupt
    transfer is caught here instead of during a build much later."""
    import gzip, lzma, bz2, zipfile, tarfile, io

    # freedesktop.org's GitLab sometimes sends bzip2 under the name .tar.gz
    # (24 Dec 2026). tarfile looks at the content when repacking, so what the
    # archive is decides here as well, not its name.
    if filename.endswith(_TAR_NAMES):
        filename = next((exts[0] for exts, magic in _MAGIC[:3] if content.startswith(magic)), filename)

    try:
        if filename.endswith((".tar.gz", ".tgz", ".crate")):  # .crate: crates.io, gzipped tar
            _drain(gzip.GzipFile(fileobj=io.BytesIO(content)))
        elif filename.endswith(".tar.xz"):
            # lzma.LZMAFile has no fileobj parameter (unlike gzip/bz2), so
            # stream through LZMADecompressor: a corrupt stream raises
            # LZMAError, and a truncated transfer is caught by the eof check
            # (a valid xz stream must reach its end marker).
            d = lzma.LZMADecompressor()
            src = io.BytesIO(content)
            while True:
                chunk = src.read(1 << 20)
                if not chunk or d.eof:
                    break
                d.decompress(chunk)
            if not d.eof:
                raise RuntimeError("truncated xz stream")
        elif filename.endswith(".tar.bz2"):
            # bz2.BZ2File lost its fileobj parameter in Python 3.13; stream
            # through BZ2Decompressor (same reasoning as the xz branch).
            d = bz2.BZ2Decompressor()
            src = io.BytesIO(content)
            while True:
                chunk = src.read(1 << 20)
                if not chunk or d.eof:
                    break
                d.decompress(chunk)
            if not d.eof:
                raise RuntimeError("truncated bz2 stream")
        elif filename.endswith((".zip", ".whl")):  # .whl: a Python wheel is a zip
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                bad = z.testzip()
                if bad is not None:
                    raise RuntimeError(f"corrupt zip member: {bad}")
        elif filename.endswith(".tar"):
            # plain tar has no integrity trailer; verify the member list
            with tarfile.open(fileobj=io.BytesIO(content)) as t:
                for _ in t:
                    pass
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(
            f"Archive for {package_name}({package_version}) failed the "
            f"integrity check: {type(e).__name__}: {e}"
        )


# The first bytes of each archive format: a cached file that does not start
# with them is not an archive (an error page saved by an older SourceStream,
# or a broken write) and is downloaded again.
_MAGIC = (
    ((".tar.xz",), b"\xfd7zXZ\x00"),
    ((".tar.gz", ".tgz", ".crate"), b"\x1f\x8b"),
    ((".tar.bz2",), b"BZh"),
    ((".zip", ".whl"), b"PK"),
)
_TAR_NAMES = tuple(e for exts, _ in _MAGIC[:3] for e in exts)


def _looks_like_archive(path):
    if path.endswith(_TAR_NAMES):
        with open(path, "rb") as f:
            return f.read(6).startswith(tuple(magic for _, magic in _MAGIC[:3]))
    for exts, magic in _MAGIC:
        if path.endswith(exts):
            with open(path, "rb") as f:
                return f.read(len(magic)) == magic
    return True


def expand_package_url(package_name, package_version):
    """Upstream URL of a package with every version placeholder expanded.

    Shared by download and repack: both must agree on the archive's file
    name in input/, otherwise a package whose file name uses a placeholder
    other than {VERSION} (icu4c-{VERSION_SEPARATE_UNDERSCORE}-src.tgz)
    downloads fine but cannot be found again when repacking.
    """
    package_version_split = package_version.split(".")

    url = SourceStream.YAML_SOURCES[package_name]["url"].replace("{VERSION}", package_version)
    url = url.replace("{VERSION_SEPARATE_UNDERSCORE}", package_version.replace(".", "_"))

    if(len(package_version_split) >= 1): url = url.replace("{VERSION_MAJOR}", package_version_split[0])
    if(len(package_version_split) >= 2): url = url.replace("{VERSION_MINOR}", package_version_split[1])
    if(len(package_version_split) >= 3): url = url.replace("{VERSION_REVISION}", package_version_split[2])
    if(len(package_version_split) >= 4): url = url.replace("{VERSION_BUILD}", package_version_split[3])
    return url


def input_filename(package_name, package_version):
    """File name of a package's downloaded archive in input/.

    Prefixed with the package name: two upstreams can publish archives with
    the same file name (SPIRV-Headers and SPIRV-Tools both serve
    vulkan-sdk-<version>.tar.gz), and with the bare name the second package
    found the first one's archive "already downloaded" and was repacked
    from it (spirv_tools shipped SPIRV-Headers, 11 Dec 2026). The URL's own
    name stays as the suffix so its extension still selects the format.
    """
    url = expand_package_url(package_name, package_version)
    return f"{package_name}--{os.path.basename(url)}"


def download_tool(package):
    package_name = package["package"]
    package_version = package["version"]

    package_url = expand_package_url(package_name, package_version)

    package_filename = input_filename(package_name, package_version)
    package_path = os.path.join(SourceStream.DIR_INPUT, package_filename)

    if os.path.exists(package_path) and not _looks_like_archive(package_path):
        logger.log.warn(f"Cached archive of \x1b[1;37m{package_name}({package_version})\x1b[0m is not an archive: downloading it again.")
        os.remove(package_path)

    if not os.path.exists(package_path):
        # Ask for the archive unencoded: some hosts (e.g. Netlify for
        # duktape.org) gzip-encode the transfer when the client advertises
        # gzip, which requests does by default. requests then returns the
        # decoded body, so its length never matches the (encoded)
        # Content-Length and the truncation check below fires falsely.
        r = requests.get(package_url, headers={"Accept-Encoding": "identity"}, timeout=120)
        # A 404 (a release not published yet) must never be cached as the
        # archive: it would be reused by every later run.
        if r.status_code != 200:
            raise RuntimeError(f"Download of {package_url} failed: HTTP {r.status_code}.")

        # Verify the download: some mirrors (e.g. SourceForge) truncate
        # transfers without an error, and a silently truncated archive gets
        # cached here and repacked into a corrupt package (tcl, 14 Nov 2026).
        expected = r.headers.get("Content-Length")
        if expected and len(r.content) != int(expected):
            raise RuntimeError(
                f"Download of {package_url} is truncated: got {len(r.content)} "
                f"of {expected} bytes."
            )
        _verify_archive(r.content, package_filename, package_name, package_version)

        # write then rename: never a half-written archive in input/
        with open(package_path + ".part", 'wb') as f:
            f.write(r.content)
        os.replace(package_path + ".part", package_path)
        logger.log.ok(f"Downloaded package \x1b[1;37m{package_name}({package_version})\x1b[0m Successfully.")
