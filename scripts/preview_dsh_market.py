"""Serve the built bundle to DSH's Discover tab on this computer."""

import argparse
import base64
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import tarfile
from threading import Timer
from urllib.parse import urlsplit


BUNDLE_FILENAME = "finals-tutor-dsh.tgz"
DEFAULT_PORT = 18473


def market_files(bundle, origin):
    payload = bundle.read_bytes()
    with tarfile.open(fileobj=BytesIO(payload), mode="r:gz") as archive:
        manifest = json.load(archive.extractfile("package/package.json"))
        locales = {}
        for language in ("zh", "en"):
            path = manifest["exports"]["./locale/*.json"].replace("*", language).removeprefix("./")
            locales[language] = json.load(archive.extractfile("package/" + path))["meta"]

    name, version = manifest["name"], manifest["version"]
    tar_path = f"/{name}/-/{name}-{version}.tgz"
    published = datetime.fromtimestamp(bundle.stat().st_mtime, timezone.utc)
    entry = {
        "name": name,
        "title": {lang: meta["title"] for lang, meta in locales.items()},
        "description": {lang: meta["description"] for lang, meta in locales.items()},
        "versions": [{
            "version": version,
            "publishTimestamp": int(published.timestamp()),
            "engines": manifest["engines"],
            "source": {"type": "npm", "registry": origin + "/"},
        }],
    }
    index = {"format": 1, "title": {"zh": "期末复习 · 本机测试", "en": "Finals Tutor local preview"},
             "plugins": [entry]}
    package_version = {
        **manifest,
        "dist": {"tarball": origin + tar_path,
                 "integrity": "sha512-" + base64.b64encode(hashlib.sha512(payload).digest()).decode("ascii")},
    }
    packument = {"name": name, "dist-tags": {"latest": version}, "versions": {version: package_version},
                 "time": {version: published.isoformat().replace("+00:00", "Z")}}
    json_files = {"/index.json": index, f"/{name}": packument, f"/{name}/{version}": package_version,
                  f"/{name}/latest": package_version, "/-/ping": {}}
    files = {path: ("application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode("utf-8"))
             for path, data in json_files.items()}
    files[tar_path] = ("application/octet-stream", payload)
    return files


class PreviewHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        item = self.server.files.get(urlsplit(self.path).path)
        if item is None:
            self.send_error(404)
            return None
        content_type, content = item
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        return content

    def do_GET(self):
        content = self.do_HEAD()
        if content is not None:
            self.wfile.write(content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--minutes", type=int, help="Stop this preview after the given number of minutes.")
    args = parser.parse_args()
    if args.minutes is not None and args.minutes <= 0:
        parser.error("--minutes must be positive")
    bundle = args.bundle or Path(__file__).resolve().parents[1] / "dist" / BUNDLE_FILENAME
    with ThreadingHTTPServer(("127.0.0.1", args.port), PreviewHandler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        server.files = market_files(bundle, origin)
        print(f"DSH Discover / index URL: {origin}/index.json", flush=True)
        timer = Timer(args.minutes * 60, server.shutdown) if args.minutes else None
        if timer:
            timer.daemon = True
            timer.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if timer:
                timer.cancel()


if __name__ == "__main__":
    main()
