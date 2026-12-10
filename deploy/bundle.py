#!/usr/bin/env python3
"""bundle.py VERSION IMAGE OUT_DIR: makes the deploy bundle of a release.

The bundle is what a server needs to run a released image with Docker Compose, and nothing else:

  watchdog-stack-VERSION-deploy/
    compose.yaml    this repository's compose.yaml, with the image pinned (IMAGE, normally name@sha256:...)
                    in place of a local build
    .env.example    the settings, to copy to .env and fill in
    rules/vouchers.example.toml   an example of the voucher rules file
    README.txt      how to start it

It writes OUT_DIR/watchdog-stack-VERSION-deploy.tar.gz and its .sha256, and prints the archive's path.
"""

import gzip
import hashlib
import io
import os
import re
import sys
import tarfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

README = """watchdog-stack {version}

Image: {image}

1. Copy .env.example to .env and fill in RPC_URL, APPLICATION and TEMPLATE_URL (and the webhook, if
   alerts should reach Discord or Slack). .env holds secrets: keep it out of any repository.
   For a template tarball that is not published, put it in ./template next to compose.yaml and set
   TEMPLATE_URL=file:///template/<file>.tar.gz. On Ethereum and Sepolia set POLL_INTERVAL=12.
   Voucher rules are optional: copy rules/vouchers.example.toml to rules/vouchers.toml, edit it, and set
   NODE_RPC_URL (the rollups node's JSON-RPC) and VOUCHER_RULES=/rules/vouchers.toml.
2. Start it:

       docker compose up -d

3. Follow it:

       docker compose logs -f sentinel
       docker compose exec sentinel tail -f /data/alerts.jsonl

One project per monitored application:

       docker compose -p <name> --env-file <file> up -d

Everything the sentinel keeps is in the "data" volume, so a restart resumes where it stopped.
Documentation: https://github.com/jplgarcia/watchdog-stack
"""


def compose(version, image):
    text = open(os.path.join(HERE, "compose.yaml")).read()
    text, builds = re.subn(r"^    build:\n      context: \.\n", "", text, flags=re.M)
    text, images = re.subn(r"^    image: .*$", f"    image: {image}", text, flags=re.M)
    text, hints = re.subn(r"docker compose up -d --build", "docker compose up -d", text)
    if (builds, images, hints) != (1, 1, 1):
        sys.exit(f"bundle.py: compose.yaml changed shape (build {builds}, image {images}, hint {hints})")
    return f"# watchdog-stack {version}: the released image, pinned.\n" + text


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    version, image, out = sys.argv[1:]
    name = f"watchdog-stack-{version}-deploy"
    files = {
        "compose.yaml": compose(version, image),
        ".env.example": open(os.path.join(HERE, ".env.example")).read(),
        "rules/vouchers.example.toml": open(os.path.join(HERE, "rules", "vouchers.example.toml")).read(),
        "README.txt": README.format(version=version, image=image),
    }
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, name + ".tar.gz")
    # Fixed owners, modes and times: the same inputs make the same archive.
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for member in sorted(files):
            data = files[member].encode()
            info = tarfile.TarInfo(f"{name}/{member}")
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            tar.addfile(info, io.BytesIO(data))
    with open(path, "wb") as f:
        with gzip.GzipFile(filename="", fileobj=f, mode="wb", mtime=0) as gz:
            gz.write(raw.getvalue())
    digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
    with open(path + ".sha256", "w") as f:
        f.write(f"{digest}  {os.path.basename(path)}\n")
    print(path)


if __name__ == "__main__":
    main()
